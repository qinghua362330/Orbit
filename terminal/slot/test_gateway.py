"""本机集成测试：真实 Claude Code CLI + 模拟上游，不需要真实凭据。"""

import json
import os
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from gateway import start_gateway
from mock_model import start_mock
from runtime import Failure, Slot
from schema import Request as ModelRequest
from turn_options import PREFIX

A = "user-a-test-key-123456789"
B = "user-b-test-key-123456789"
TOOL = {
    "name": "order_status",
    "description": "Look up an order by ID.",
    "input_schema": {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
    },
}
ALMA_BASH = {
    "name": "Bash",
    "input_schema": {
        "type": "object",
        "properties": {
            "command": {"type": "string", "minLength": 1},
            "description": {"type": "string", "minLength": 1},
            "timeout_ms": {"type": "integer", "minimum": 1000, "maximum": 600000},
            "run_in_background": {"type": "boolean"},
        },
        "required": ["command", "description"],
        "additionalProperties": False,
    },
}


def user(content):
    return {"role": "user", "content": content}


def assistant(reply):
    return {"role": "assistant", "content": reply["content"]}


def result(call_id, content):
    return user([{"type": "tool_result", "tool_use_id": call_id, "content": content}])


def text_of(reply):
    return "".join(b["text"] for b in reply["content"] if b["type"] == "text")


class ToolStopTests(unittest.TestCase):
    """Synthetic CLI frames and in-memory MCP receipts, without a subprocess."""

    def setUp(self):
        with patch("runtime.tempfile.TemporaryDirectory") as temp:
            temp.return_value.name = "/unused"
            self.slot = Slot("fixture")
        self.addCleanup(self.slot.close)
        self.slot.folder = Mock()
        self.slot.folder.iterdir.return_value = ()
        self.req = ModelRequest(
            {
                "model": "sonnet",
                "messages": [user("check")],
                "tools": [
                    TOOL,
                    {"type": "web_search_20250305", "name": "web_search"},
                ],
            },
            native_cache=True,
        )
        self.req.path = "/v1/messages"
        self.stream = []

    @staticmethod
    def draft(args, identity="private"):
        return (
            {"type": "tool_use", "id": identity, "name": PREFIX + TOOL["name"]},
            {"type": "input_json_delta", "partial_json": args},
        )

    @staticmethod
    def receipt(identity, value):
        path = Mock(suffix=".call")
        path.read_text.return_value = json.dumps(
            {"id": identity, "name": TOOL["name"], "input": {"id": value}}
        )
        return path

    def turn(self, reason, *blocks, open_last=False, prior=None, tail="cli_end"):
        frames = [{"type": "message_start", "message": {"usage": {"input_tokens": 4}}}]
        for i, (block, delta) in enumerate(blocks):
            frames.append({"type": "content_block_start", "content_block": block})
            for item in delta if isinstance(delta, list) else [delta]:
                frames.append({"type": "content_block_delta", "delta": item})
            if not open_last or i + 1 < len(blocks):
                frames.append({"type": "content_block_stop"})
        if prior:
            frames.append({"type": "message_delta", "delta": {"stop_reason": prior}})
        frames.extend(
            [
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": reason, "stop_details": {"type": "test"}},
                    "usage": {"output_tokens": 37, "cache_read_input_tokens": 11},
                },
                {"type": "message_stop"},
                {"type": tail},
            ]
        )
        self.slot.events = iter(frames)
        self.stream.clear()
        return self.slot.turn(self.req, self.stream.append)

    def test_non_tool_stops_keep_text_hosted_blocks_indices_and_final_usage(self):
        before = ({"type": "text"}, {"type": "text_delta", "text": "before"})
        hosted = (
            {"type": "server_tool_use", "id": "srv", "name": "web_search", "input": {}},
            {"type": "input_json_delta", "partial_json": '{"query":"public"}'},
        )
        after = ({"type": "text"}, {"type": "text_delta", "text": "after"})
        for reason in ("refusal", "max_tokens"):
            with self.subTest(reason=reason):
                msg = self.turn(
                    reason,
                    before,
                    self.draft('{"id":"private"}'),
                    hosted,
                    self.draft('{"id":', "private2"),
                    after,
                )
                self.assertEqual(msg["stop_reason"], reason)
                self.assertEqual(msg["stop_details"], {"type": "test"})
                self.assertEqual(text_of(msg), "beforeafter")
                self.assertEqual(len(msg["content"]), 3)
                self.assertEqual(msg["content"][1]["type"], "server_tool_use")
                self.assertEqual(msg["content"][1]["input"], {"query": "public"})
                self.assertNotIn("private", json.dumps([msg, self.stream]))
                self.assertEqual(
                    [e["index"] for e in self.stream if "index" in e],
                    [0, 0, 0, 1, 1, 1, 2, 2, 2],
                )
                usage = {
                    "input_tokens": 4,
                    "output_tokens": 37,
                    "cache_read_input_tokens": 11,
                }
                self.assertEqual(msg["usage"], usage)
                self.assertEqual(self.slot.meter_usage, usage)
                self.assertFalse(self.slot.pending)
                self.assertTrue(self.slot.discard_cli)
                self.assertEqual(self.slot.warm_until, 0)
        self.slot.folder.glob.assert_not_called()

    def test_truncated_last_draft_has_no_handoff_even_without_a_block_stop(self):
        msg = self.turn("max_tokens", self.draft('{"id":'), open_last=True)
        self.assertEqual(msg["content"], [])
        self.assertEqual([e["type"] for e in self.stream], ["message_start"])
        self.assertEqual(msg["stop_reason"], "max_tokens")
        self.assertFalse(self.slot.pending)

    def test_declined_draft_with_live_callback_fails_closed_even_at_cli_end(self):
        path = self.receipt("private", "secret")
        for reads in ([[path]], [[], [path]]):
            self.slot.folder.iterdir.side_effect = reads
            with self.assertRaisesRegex(Failure, "Unexpected MCP callback"):
                self.turn("refusal", self.draft('{"id":"secret"}'))
            self.assertEqual(self.slot.interruption, "tool_interrupted")
            self.assertTrue(self.slot.discard_cli)
            self.assertFalse(self.slot.pending)
            self.assertEqual(self.slot.meter_usage["output_tokens"], 37)
            self.assertEqual(len(self.stream), 1)
        path.rename.assert_not_called()

    def test_late_callback_cannot_stall_the_cli_result_wait(self):
        self.slot.deadline = time.monotonic() + 30
        self.slot.discard_cli = True
        self.slot.folder.iterdir.side_effect = [(), [self.receipt("a", "42")]]
        with patch("runtime.selectors.DefaultSelector") as selector:
            wait = selector.return_value.__enter__.return_value.select
            wait.return_value = []
            with self.assertRaisesRegex(Failure, "Unexpected MCP callback"):
                next(self.slot.read_cli(Mock()))
            wait.assert_called_once_with(0.1)

    def test_refusal_with_no_draft_checks_for_orphans_but_keeps_a_clean_cli(self):
        msg = self.turn("refusal")
        self.assertEqual(msg["stop_reason"], "refusal")
        self.assertFalse(self.slot.discard_cli)
        self.slot.folder.iterdir.return_value = [self.receipt("a", "42")]
        with self.assertRaisesRegex(Failure, "Unexpected MCP callback"):
            self.turn("refusal")
        self.assertTrue(self.slot.discard_cli)

    def test_no_success_for_unproven_stops_or_invalid_real_tool_arguments(self):
        for reason, args, error, extra in (
            ("tool_use", '{"id":', "Invalid tool input JSON", {}),
            ("tool_use", "[]", "JSON object", {}),
            ("end_turn", "{}", "Incomplete model response", {}),
            (None, "{}", "Incomplete model response", {}),
            ("refusal", "{}", "Conflicting model stop", {"prior": "tool_use"}),
            ("max_tokens", "{}", "Unexpected follow-up", {"tail": "message_start"}),
        ):
            with self.subTest(reason=reason, error=error):
                with self.assertRaisesRegex(Failure, error) as failure:
                    self.turn(reason, self.draft(args), **extra)
                self.assertEqual(failure.exception.code, 502)
                self.assertEqual(self.slot.meter_usage["output_tokens"], 37)
                self.assertEqual([e["type"] for e in self.stream], ["message_start"])
                self.assertFalse(self.slot.pending)
        self.slot.folder.glob.assert_not_called()

    def test_real_tool_still_requires_strict_schema_before_receipt(self):
        contract = object()
        self.req.strict = {TOOL["name"]: contract}
        with (
            patch("runtime.contracts.matches", return_value=False) as validate,
            self.assertRaisesRegex(Failure, "strict schema"),
        ):
            self.turn("tool_use", self.draft('{"id":3}'))
        validate.assert_called_once_with(contract, {"id": 3})
        self.slot.folder.glob.assert_not_called()
        self.assertEqual(self.slot.meter_usage["output_tokens"], 37)

    def test_bad_second_callback_cannot_publish_the_first_call(self):
        first = self.receipt("a", "1")
        self.slot.folder.glob.return_value = [first, self.receipt("b", "wrong")]
        with self.assertRaisesRegex(Failure, "MCP arguments changed"):
            self.turn(
                "tool_use", self.draft('{"id":"1"}', "a"), self.draft('{"id":"2"}', "b")
            )
        first.rename.assert_not_called()
        self.assertEqual([e["type"] for e in self.stream], ["message_start"])
        self.assertFalse(self.slot.pending)
        self.assertTrue(self.slot.discard_cli)

    def test_serial_mcp_callbacks_are_still_checked_on_delivery(self):
        a, b = self.receipt("a", "1"), self.receipt("b", "2")
        # The serial callback becomes visible only after the first reply.
        arrived = [a]
        self.slot.folder.glob.side_effect = lambda _: tuple(arrived)
        a.rename.side_effect = lambda _: arrived.remove(a)
        b.rename.side_effect = lambda _: arrived.remove(b)
        msg = self.turn(
            "tool_use", self.draft('{"id":"1"}', "a"), self.draft('{"id":"2"}', "b")
        )
        first, second = msg["content"]
        results = {second["id"]: "two", first["id"]: "one"}
        with patch("runtime.publish") as send:
            send.side_effect = (
                lambda _, value: arrived.append(b) if value == "one" else None
            )
            with self.assertRaises(Failure) as partial:
                self.slot.deliver({first["id"]: "one"})
            self.assertEqual(partial.exception.code, 409)
            send.assert_not_called()
            self.slot.deliver(results)
            with self.assertRaises(Failure) as replay:
                self.slot.deliver(results)
            self.assertEqual(replay.exception.code, 409)
            self.assertEqual(
                [call.args[1] for call in send.call_args_list], ["one", "two"]
            )
        self.assertFalse(self.slot.pending)
        self.assertFalse(self.slot.outstanding)

    def test_parallel_receipts_follow_results_even_if_arrival_order_differs(self):
        for initial in (("a", "b"), ("b", "a")):
            with self.subTest(initial=initial):
                paths = {k: self.receipt(k, v) for k, v in (("a", "1"), ("b", "2"))}
                self.slot.folder.glob.return_value = [paths[k] for k in initial]
                msg = self.turn(
                    "tool_use",
                    self.draft('{"id":"1"}', "a"),
                    self.draft('{"id":"2"}', "b"),
                )
                first, second = [b["id"] for b in msg["content"]]
                self.assertEqual(list(self.slot.pending), [first, second])
                results = {
                    second: {"isError": True, "content": ["2"]},
                    first: {"content": ["1"]},
                }
                sent = []

                def record(path, answer):
                    sent.append((path, answer))

                def confirmed():
                    self.assertEqual(self.slot.waiting_result[0], "b")
                    self.assertEqual(len(sent), 1)
                    yield {"type": "receipt_seen"}

                self.slot.events = confirmed()
                with patch("runtime.publish", side_effect=record):
                    self.slot.deliver(results)
                    with self.assertRaises(Failure):
                        self.slot.deliver(results)
                self.assertEqual(list(results), [second, first])
                self.assertEqual(
                    sent,
                    [
                        (paths["b"].with_suffix(".reply"), results[second]),
                        (paths["a"].with_suffix(".reply"), results[first]),
                    ],
                )
                self.assertIsNone(self.slot.waiting_result)
                self.assertFalse(self.slot.readers)
                self.assertFalse(self.slot.pending)

    def test_new_callbacks_extend_the_grace_for_a_slow_sibling_without_blocking_serial_calls(
        self,
    ):
        a, b, c = [self.receipt(key, key) for key in "abc"]
        self.slot.folder.glob.side_effect = [[a], [b], [], [c]]
        msg = self.turn(
            "tool_use", *(self.draft(json.dumps({"id": key}), key) for key in "abc")
        )
        results = {m["id"]: m["input"] for m in reversed(msg["content"])}
        self.slot.events = iter([{"type": "receipt_seen"}, {"type": "receipt_seen"}])
        clock = [0.0]

        def delay(_):
            clock[0] += 0.025

        with (
            patch("runtime.publish") as send,
            patch("runtime.time.monotonic", side_effect=lambda: clock[0]),
            patch("runtime.time.sleep", side_effect=delay),
        ):
            self.slot.deliver(results)
            self.assertEqual(
                [c.args[1]["id"] for c in send.call_args_list], list("cba")
            )
        self.assertFalse(self.slot.outstanding)
        self.assertEqual(self.slot.folder.glob.call_count, 4)

    def test_batch_confirmation_is_top_level_and_bound_to_private_id_and_session(self):
        acknowledgement = {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "internal"}],
            },
            "session_id": self.slot.id,
            "parent_tool_use_id": None,
        }
        self.assertTrue(self.slot._confirmed_result(acknowledgement, "internal"))
        self.assertFalse(self.slot._confirmed_result(acknowledgement, "stale"))
        for override in (
            {"session_id": None},
            {"parent_tool_use_id": "nested"},
            {"type": "assistant"},
            {"session_id": "other"},
            {"message": {"role": "user", "content": "internal"}},
            {"message": dict(acknowledgement["message"], role="assistant")},
            {
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "tool_use_id": "internal"}],
                }
            },
        ):
            self.assertFalse(
                self.slot._confirmed_result({**acknowledgement, **override}, "internal")
            )

    def test_timeout_preserves_a_partial_cli_frame_and_never_uses_a_second_reader(self):
        readfd, writefd = os.pipe()
        self.addCleanup(os.close, readfd)
        self.addCleanup(os.close, writefd)
        with os.fdopen(readfd, "rb", closefd=False) as stream:
            frames = self.slot.events = self.slot.read_cli(Mock(stdout=stream))
            self.addCleanup(frames.close)
            os.write(writefd, b'{"type":"stream_')
            self.assertFalse(self.slot._confirm_result("a", time.monotonic() + 0.04))
            self.assertIsNone(self.slot.waiting_result)
            os.write(writefd, b'event","event":{"type":"message_start"}}\n')
            self.slot.deadline = time.monotonic() + 1
            self.assertEqual(next(frames), {"type": "message_start"})

    def test_readers_reject_json_boolean_for_number_before_accepting_any_callback(self):
        for actual in (True, {"n": [True]}):
            wanted = 1 if actual is True else {"n": [1]}
            callback = self.receipt("a", actual)
            self.slot.folder.glob.return_value = [callback]
            with self.assertRaisesRegex(Failure, "MCP arguments changed"):
                self.turn("tool_use", self.draft(json.dumps({"id": wanted}), "a"))
            callback.rename.assert_not_called()

    def test_late_callback_cannot_redirect_a_waiting_reply(self):
        for b in (self.receipt("a", "1"), self.receipt("b", "tampered")):
            a = self.receipt("a", "1")
            self.slot.folder.glob.side_effect = [[a], [b]]
            msg = self.turn(
                "tool_use", self.draft('{"id":"1"}', "a"), self.draft('{"id":"2"}', "b")
            )
            results = {v["id"]: v["input"] for v in msg["content"]}
            with patch("runtime.publish") as send:
                with self.assertRaises(Failure):
                    self.slot.deliver(results)
                send.assert_not_called()
                self.assertFalse(self.slot.pending)
                self.assertTrue(self.slot.discard_cli)
                self.assertEqual(self.slot.interruption, "tool_interrupted")
                with self.assertRaises(Failure):
                    self.slot.deliver(results)
                send.assert_not_called()

    def test_missing_receipt_signal_uses_one_timeout_for_the_entire_batch(self):
        self.slot.folder.glob.return_value = [self.receipt(x, x) for x in "abc"]
        msg = self.turn(
            "tool_use", *(self.draft(json.dumps({"id": x}), x) for x in "abc")
        )
        results = {m["id"]: m["input"] for m in reversed(msg["content"])}
        self.slot.events = iter([{"type": "receipt_timeout"}])
        with patch("runtime.publish") as send:
            self.slot.deliver(results)
            self.assertEqual(
                [x.args[1] for x in send.call_args_list], list(results.values())
            )
        self.assertIsNone(self.slot.waiting_result)

    def test_argument_fragments_follow_confirmation_and_cannot_reveal_discarded_fields(
        self,
    ):
        canonical = '{"id":"42"}'
        for parts, expected in (
            (['{"id"', ':"42"}'], ['{"id"', ':"42"}']),
            (['{"id":"not-visible",', '"id":"42"}'], [canonical]),
        ):
            path = self.receipt("private", "42")
            self.slot.folder.glob.return_value = [path]
            path.rename.side_effect = lambda _: self.assertEqual(len(self.stream), 1)
            block, _ = self.draft("")
            deltas = [
                {"type": "input_json_delta", "partial_json": part} for part in parts
            ]
            msg = self.turn("tool_use", (block, deltas))
            self.assertEqual(msg["content"][0]["input"], {"id": "42"})
            self.assertEqual(
                [
                    e["delta"]["partial_json"]
                    for e in self.stream
                    if e["type"] == "content_block_delta"
                ],
                expected,
            )
            self.assertNotIn("not-visible", json.dumps(self.stream))
            path.rename.assert_called_once()
            self.slot.pending.clear()

    def test_real_tool_requires_matching_receipt_before_public_events(self):
        path = self.receipt("private", "42")
        self.slot.folder.glob.return_value = [path]
        path.rename.side_effect = lambda _: self.assertEqual(len(self.stream), 1)
        msg = self.turn("tool_use", self.draft('{"id":"42"}'))
        path.rename.assert_called_once()
        (block,) = msg["content"]
        self.assertEqual(block["input"], {"id": "42"})
        self.assertEqual(set(self.slot.pending), {block["id"]})
        self.assertNotIn("private", json.dumps([msg, self.stream]))
        self.assertEqual(msg["stop_reason"], "tool_use")
        self.assertEqual(self.stream[1]["content_block"]["id"], block["id"])
        self.assertFalse(self.slot.discard_cli)


class GatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mock = start_mock()
        cls.addClassCleanup(mock.server_close)
        cls.addClassCleanup(mock.shutdown)
        gateway = start_gateway(
            {A: "fake-a", B: "fake-b"},
            base_url=f"http://127.0.0.1:{mock.server_port}",
            port=0,
            tool_timeout=10,
        )
        cls.addClassCleanup(gateway.server_close)
        cls.addClassCleanup(gateway.shutdown)
        cls.url = f"http://127.0.0.1:{gateway.server_port}/v1/messages"

    def post(self, messages, *, key=A, bearer=False, status=200, **extra):
        body = {"model": "sonnet", "max_tokens": 512, "messages": messages, **extra}
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
        }
        if key is not None:
            if bearer:
                headers["Authorization"] = f"Bearer {key}"
            else:
                headers["x-api-key"] = key
        request = Request(self.url, data=json.dumps(body).encode(), headers=headers)
        try:
            response = build_opener(ProxyHandler({})).open(request, timeout=30)
        except HTTPError as error:
            response = error
        with response:
            raw = response.read().decode("utf-8")
            self.assertEqual(response.status, status, raw[:1000])
            if status != 200:
                return
            if extra.get("stream"):
                self.assertEqual(
                    response.headers.get_content_type(), "text/event-stream"
                )
                return [
                    json.loads(line[5:])
                    for line in raw.splitlines()
                    if line.startswith("data:") and line[5:].strip()
                ]
            reply = json.loads(raw)
            self.assertEqual(reply["type"], "message")
            self.assertEqual(reply["role"], "assistant")
            return reply

    def test_invalid_credentials(self):
        for key in (None, "invalid-user-key"):
            with self.subTest(key=key):
                self.post([user("hello")], key=key, status=401)

    def test_invalid_messages(self):
        for messages in ([], "invalid"):
            with self.subTest(messages=messages):
                self.post(messages, status=400)

    def test_multiturn(self):
        messages = [user("记住 nori-618")]
        first = self.post(messages, bearer=True)
        self.assertEqual(first["stop_reason"], "end_turn")
        self.assertEqual(text_of(first), "echo: 记住 nori-618")
        second = self.post([*messages, assistant(first), user("history?")])
        self.assertIn("nori-618", text_of(second))
        self.assertIn("history?", text_of(second))

    def test_sse(self):
        events = self.post([user("流式 café")], stream=True)
        kinds = [event["type"] for event in events if event["type"] != "ping"]
        self.assertEqual(kinds[0], "message_start")
        self.assertEqual(kinds[-2:], ["message_delta", "message_stop"])
        self.assertIn("content_block_start", kinds)
        self.assertIn("content_block_stop", kinds)
        deltas = [
            e["delta"]["text"]
            for e in events
            if e["type"] == "content_block_delta" and e["delta"]["type"] == "text_delta"
        ]
        self.assertEqual("".join(deltas), "echo: 流式 café")
        end = next(e for e in events if e["type"] == "message_delta")
        self.assertEqual(end["delta"]["stop_reason"], "end_turn")

    def test_sse_tool_roundtrip(self):
        prompts = [user("lookup using SSE")]
        events = self.post(prompts, tools=[TOOL], stream=True)
        (call,) = [
            e["content_block"]
            for e in events
            if e["type"] == "content_block_start"
            and e["content_block"]["type"] == "tool_use"
        ]
        args = "".join(
            e["delta"]["partial_json"]
            for e in events
            if e["type"] == "content_block_delta"
            and e["delta"]["type"] == "input_json_delta"
        )
        if args:
            call["input"] = json.loads(args)
        self.assertEqual(call["name"], TOOL["name"])
        self.assertEqual(call["input"], {"id": "42"})
        end = next(e for e in events if e["type"] == "message_delta")
        self.assertEqual(end["delta"]["stop_reason"], "tool_use")
        turn = {"role": "assistant", "content": [call]}
        reply = self.post(
            [*prompts, turn, result(call["id"], "ok")],
            tools=[TOOL],
        )
        self.assertEqual(text_of(reply), "result: ok")

    def test_tool_isolation_and_replay(self):
        # 两个用户发出相同请求，模拟上游有意给出相同的模型工具 ID。
        # 网关需要为两个调用分配独立的外部 ID，并校验提交者身份。
        prompts = [user("lookup order 42")]
        pending = {}
        for key in (A, B):
            reply = self.post(prompts, key=key, tools=[TOOL])
            self.assertEqual(reply["stop_reason"], "tool_use")
            (call,) = [b for b in reply["content"] if b["type"] == "tool_use"]
            self.assertEqual(call["name"], TOOL["name"])
            self.assertEqual(call["input"], {"id": "42"})
            pending[key] = (assistant(reply), call["id"])
        self.assertNotEqual(pending[A][1], pending[B][1])

        def submit(owner, key, content, status=200):
            turn, call_id = pending[owner]
            return self.post(
                [*prompts, turn, result(call_id, content)],
                key=key,
                tools=[TOOL],
                status=status,
            )

        submit(A, B, "wrong-owner", 409)
        second = submit(B, B, "private-B")
        self.assertEqual(text_of(second), "result: private-B")
        submit(B, B, "private-B", 409)
        first = submit(A, A, "private-A")
        self.assertEqual(text_of(first), "result: private-A")


if __name__ == "__main__":
    unittest.main(verbosity=2)
