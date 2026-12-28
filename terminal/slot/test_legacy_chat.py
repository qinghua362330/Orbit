"""Legacy Chat functions over a local Unix socket pair. No CLI or tool execution."""

import json
import unittest
from unittest.mock import Mock, patch

import runtime
from openai_compat import Adapter
from schema import Request, digest
from test_gateway import A, B
from test_preclaim import channel, packet, receive
from test_recovery import OfflineHistoryCase
from turn_options import PREFIX, bridge_name


CHAT = "/v1/chat/completions"
NAME = "fixture_order"
FN = {
    "name": NAME,
    "parameters": {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
    },
}
USER = {"role": "user", "content": "order?"}
CHOICE = {"name": NAME}
CALL = {"name": NAME, "arguments": '{"id":"42"}'}
ASSISTANT = {"role": "assistant", "content": None, "function_call": CALL}
RESULT = {"role": "function", "name": NAME, "content": "delivered"}
BODY = {"model": "sonnet", "messages": [USER], "functions": [FN]}


class LegacyChatTests(unittest.TestCase):
    def test_legacy_maps_to_the_same_declared_contract_without_parallel_permissions(
        self,
    ):
        for choice, expected in (
            ("auto", "auto"),
            ("none", "none"),
            ("required", "any"),
            ("any", "any"),
            (NAME, "tool"),
            (CHOICE, "tool"),
            ({"type": "function", "function": CHOICE}, "tool"),
        ):
            with self.subTest(choice=choice):
                payload = {**BODY, "function_call": choice}
                before = json.dumps(payload)
                a = Adapter(CHAT, payload)
                self.assertEqual(json.dumps(payload), before)
                self.assertEqual(a.legacy_call_id, "call_fn_1")
                spec = a.body["tool_choice"]
                self.assertEqual(spec["type"], expected)
                if expected == "tool":
                    self.assertEqual(spec["name"], NAME)
                self.assertEqual(
                    spec.get("disable_parallel_tool_use"),
                    True if expected != "none" else None,
                )
                self.assertNotIn("functions", a.body)
                self.assertEqual(a.body["tools"][0]["input_schema"], FN["parameters"])
                self.assertEqual(set(Request(a.body).tools), {NAME})

    def test_history_pairs_by_original_index_and_name(self):
        a = Adapter(
            CHAT,
            {
                **BODY,
                "messages": [
                    {"role": "system", "content": "fixture"},
                    USER,
                    ASSISTANT,
                    RESULT,
                    ASSISTANT,
                    RESULT,
                ],
            },
        )
        m = a.body["messages"]
        for assistant_index, public in [(1, "call_fn_2"), (3, "call_fn_4")]:
            self.assertEqual(m[assistant_index]["content"][0]["id"], public)
            self.assertEqual(
                m[assistant_index + 1]["content"][0]["tool_use_id"], public
            )
        self.assertEqual(a.legacy_call_id, "call_fn_6")

    def test_completed_legacy_history_can_precede_modern_calls_without_id_collisions(
        self,
    ):
        base = {"tools": [{"type": "function", "function": FN}]}
        history = [USER, ASSISTANT, RESULT, ASSISTANT, RESULT]
        modern = {
            "role": "assistant",
            "tool_calls": [{"id": "modern", "type": "function", "function": CALL}],
        }
        result = {"role": "tool", "tool_call_id": "modern", "content": "ok"}
        a = Adapter(CHAT, {**base, "messages": [*history, modern, result]})
        self.assertIsNone(a.legacy_call_id)
        self.assertEqual(
            [m["content"][0]["tool_use_id"] for m in a.body["messages"][2::2]],
            ["call_fn_1", "call_fn_3", "modern"],
        )
        for tail in (
            [],
            [USER],
            [modern, {**result, "tool_call_id": "call_fn_1"}],
            [
                {
                    **modern,
                    "tool_calls": [{**modern["tool_calls"][0], "id": "call_fn_3"}],
                },
                result,
            ],
        ):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                Adapter(CHAT, {**base, "messages": [*history, *tail]})

    def test_never_treat_mixed_protocols_or_ambiguous_results_as_declarations(self):
        for invalid in (
            {"tools": []},
            {"tool_choice": "auto"},
            {"parallel_tool_calls": True},
            {"web_search_options": {}},
            {"function_call": {"name": "other"}},
            {"function_call": {"type": "allowed_tools", "tools": []}},
            {"function_call": {"name": NAME, "arguments": "do not echo this"}},
            {"functions": [FN, FN]},
            {"functions": [{"type": "mcp", **FN}]},
            {"functions": [{**FN, "description": ["invalid"]}]},
            {"functions": [{**FN, "parameters": "invalid"}]},
            {"functions": [{**FN, "allowed_callers": ["direct"]}]},
            {"functions": [FN] * 65},
            {"functions": "not-a-list"},
            {"functions": [], "function_call": "required"},
        ):
            with (
                self.subTest(key=next(iter(invalid))),
                self.assertRaises(ValueError) as exc,
            ):
                Adapter(CHAT, {**BODY, **invalid})
            self.assertNotIn("do not echo this", str(exc.exception))
        for tail in (
            [RESULT],
            [ASSISTANT],
            [ASSISTANT, USER, RESULT],
            [ASSISTANT, RESULT, RESULT],
            [ASSISTANT, {**RESULT, "name": "unknown"}],
            [ASSISTANT, {**RESULT, "tool_call_id": "call_fn_1"}],
            [{**ASSISTANT, "role": "user"}, RESULT],
            [{**ASSISTANT, "tool_calls": []}, RESULT],
            [{**ASSISTANT, "id": "foreign"}, RESULT],
            [{**ASSISTANT, "function_call": {**CALL, "name": "not_declared"}}, RESULT],
            [{**ASSISTANT, "function_call": {**CALL, "arguments": "NaN"}}, RESULT],
            [ASSISTANT, {"role": "tool", "tool_call_id": "call_fn_1", "content": "x"}],
            [{"type": "function_call_output", "call_id": "call_fn_1", "output": "x"}],
        ):
            with self.subTest(tail=tail), self.assertRaises((ValueError, TypeError)):
                Adapter(CHAT, {**BODY, "messages": [USER, *tail]})
        with self.assertRaises(ValueError):
            Adapter("/v1/responses", {"input": "test", "functions": [FN]})

    def test_empty_and_split_arguments_match_the_json_contract(self):
        for chunks, expected in (([], {}), (['{"id":', '"42"}'], {"id": "42"})):
            a = Adapter(CHAT, BODY)
            block = {"type": "tool_use", "id": "private", "name": NAME, "input": {}}
            data = [
                {"type": "message_start", "message": {}},
                {"type": "content_block_start", "index": 0, "content_block": block},
                *[
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "input_json_delta", "partial_json": part},
                    }
                    for part in chunks
                ],
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
                {"type": "message_stop"},
            ]
            outputs = [value for event in data for _, value in a.events(event)]
            self.assertEqual(outputs[-1], "[DONE]")
            self.assertEqual(
                outputs[-3]["choices"][0]["finish_reason"], "function_call"
            )
            self.assertEqual(outputs[-2]["choices"], [])
            self.assertIn("usage", outputs[-2])
            deltas = [
                x["choices"][0]["delta"].get("function_call", {}) for x in outputs[:-2]
            ]
            self.assertEqual(deltas[1]["name"], NAME)
            self.assertEqual(
                json.loads("".join(x.get("arguments", "") for x in deltas)), expected
            )
            self.assertNotIn("private", json.dumps(outputs))

    def test_undeclared_disabled_and_parallel_calls_are_not_projected(self):
        good = {"type": "tool_use", "id": "a", "name": NAME, "input": {}}
        for opts, blocks in (
            ({"function_call": "none"}, [good]),
            ({}, [good, {**good, "id": "b"}]),
            ({}, [{**good, "name": "other"}]),
        ):
            with self.assertRaises(ValueError):
                Adapter(CHAT, {**BODY, **opts}).response(
                    {"stop_reason": "tool_use", "content": blocks}
                )


def cli_frames(tool):
    yield {"type": "message_start", "message": {"usage": {"input_tokens": 7}}}
    if tool:
        start = {
            "type": "tool_use",
            "id": "fixture_cli",
            "name": PREFIX + bridge_name(NAME),
        }
        delta = {"type": "input_json_delta", "partial_json": CALL["arguments"]}
    else:
        start = {"type": "text"}
        delta = {"type": "text_delta", "text": "done"}
    yield {"type": "content_block_start", "content_block": start}
    yield {"type": "content_block_delta", "delta": delta}
    yield {"type": "content_block_stop"}
    yield {
        "type": "message_delta",
        "delta": {"stop_reason": "tool_use" if tool else "end_turn"},
        "usage": {"output_tokens": 3},
    }
    yield {"type": "message_stop"}
    if not tool:
        yield {"type": "cli_end"}


class LegacyWireTests(OfflineHistoryCase):
    """Exercise the real HTTP handler, history ledger, tool relay and cancellation guards."""

    def setUp(self):
        super().setUp()
        self.g.users = {digest(A), digest(B)}
        self.enterContext(patch.object(self.g.login, "check_ready"))
        self.enterContext(patch.object(runtime.Slot, "configure_turn"))
        self.enterContext(patch.object(runtime.Slot, "launch", self.launch))
        self.publish = self.enterContext(patch("runtime.publish"))

    @staticmethod
    def launch(slot, req, *_):
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.folder = slot.scratch

        def stream():
            if not slot.turns:
                # Drive the real reader and ID check with a local fixture.
                (slot.folder / "fixture.call").write_text(
                    json.dumps(
                        {
                            "id": "fixture_cli",
                            "name": bridge_name(NAME),
                            "input": json.loads(CALL["arguments"]),
                        }
                    ),
                    encoding="utf8",
                )
                yield from cli_frames(True)
            yield from cli_frames(False)

        slot.events = stream()

    def post(self, body, status=200, *, key=A, fields=""):
        with channel(self.g) as sock:
            sock.sendall(
                packet(
                    key=key, body=json.dumps(body).encode(), fields=fields, path=CHAT
                )
            )
            code, headers, data = receive(sock)
        self.assertEqual(code, status, data[:240])
        for private in (b"fixture_cli", b"call_fn_", b"toolu_"):
            self.assertNotIn(private, data)
        if status == 200 and body.get("stream"):
            result = [
                line[5:].strip()
                for line in data.splitlines()
                if line.startswith(b"data:")
            ]
            self.assertEqual(result.pop(), b"[DONE]")
            return headers, [json.loads(row) for row in result]
        return headers, json.loads(data)

    def first(self, *, stream=False, fields=""):
        headers, reply = self.post(
            {
                **BODY,
                "stream": stream,
                "stream_options": {"include_usage": True},
            },
            fields=fields,
        )
        if stream:
            self.assertEqual(reply[-1]["usage"]["completion_tokens"], 3)
            self.assertEqual(reply[-2]["choices"][0]["finish_reason"], "function_call")
            chunks = [
                item["choices"][0]["delta"].get("function_call", {})
                for item in reply[:-1]
            ]
            fn = {
                "name": next(c["name"] for c in chunks if "name" in c),
                "arguments": "".join(c.get("arguments", "") for c in chunks),
            }
            message = {"role": "assistant", "content": None, "function_call": fn}
        else:
            self.assertEqual(reply["choices"][0]["finish_reason"], "function_call")
            message = reply["choices"][0]["message"]
            self.assertNotIn("tool_calls", message)
        self.assertEqual(message["function_call"]["name"], NAME)
        self.assertEqual(
            json.loads(message["function_call"]["arguments"]), {"id": "42"}
        )
        self.publish.assert_not_called()
        return headers["X-Session-ID"], {**BODY, "messages": [USER, message, RESULT]}

    def test_json_history_rejects_foreign_and_replayed_delivery_then_continues(self):
        sid, body = self.first()
        assistant = body["messages"][1]
        self.post(body, 409, key=B)
        self.post({**body, "max_tokens": 128}, 409)
        self.post({**body, "metadata": {"user_id": "foreign"}}, 409)
        self.post(
            {
                **body,
                "messages": [
                    USER,
                    {**assistant, "function_call": {**CALL, "arguments": "{}"}},
                    RESULT,
                ],
            },
            409,
        )
        self.post(
            {**body, "messages": [USER, assistant, {**RESULT, "name": "wrong"}]}, 400
        )
        self.post(
            {
                "model": "sonnet",
                "tools": [{"type": "function", "function": FN}],
                "messages": [
                    USER,
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {"id": "call_fn_1", "type": "function", "function": CALL}
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_fn_1", "content": "modern"},
                ],
            },
            409,
        )
        self.publish.assert_not_called()
        headers, reply = self.post(body)
        self.assertEqual(headers["X-Session-ID"], sid)
        self.assertEqual(reply["choices"][0]["message"]["content"], "done")
        self.publish.assert_called_once()
        self.assertEqual(
            self.publish.call_args.args[1]["content"][0]["text"], "delivered"
        )
        self.post(body, 409)
        self.publish.assert_called_once()
        headers, _ = self.post(
            {
                **body,
                "messages": [*body["messages"], reply["choices"][0]["message"], USER],
            }
        )
        self.assertEqual(headers["X-Session-ID"], sid)

    def test_streamed_function_result_stays_on_the_original_session(self):
        label = "X-Conversation-ID: fixture-thread\r\n"
        sid, body = self.first(stream=True, fields=label)
        self.post(body, 409, fields="X-Conversation-ID: other-thread\r\n")
        self.publish.assert_not_called()
        headers, _ = self.post(body, fields=label)
        self.assertEqual(headers["X-Session-ID"], sid)
        self.publish.assert_called_once()

    def test_modern_client_continues_a_completed_legacy_transcript(self):
        sid, body = self.first()
        _, reply = self.post(body)
        headers, _ = self.post(
            {
                "model": "sonnet",
                "tools": [{"type": "function", "function": FN}],
                "messages": [*body["messages"], reply["choices"][0]["message"], USER],
            }
        )
        self.assertEqual(headers["X-Session-ID"], sid)
        self.publish.assert_called_once()

    def test_ambiguous_identical_histories_require_the_exact_session(self):
        sid, body = self.first()
        other, _ = self.first()
        self.assertNotEqual(sid, other)
        self.post(body, 409)
        self.publish.assert_not_called()
        headers, _ = self.post(body, fields=f"X-Session-ID: {sid}\r\n")
        self.assertEqual(headers["X-Session-ID"], sid)
        self.publish.assert_called_once()
        # A retry losing its header must not consume the second identical
        # pending function merely because only one candidate is now left.
        self.post(body, 409)
        self.publish.assert_called_once()
        headers, _ = self.post(body, fields=f"X-Session-ID: {other}\r\n")
        self.assertEqual(headers["X-Session-ID"], other)
        self.assertEqual(self.publish.call_count, 2)


if __name__ == "__main__":
    unittest.main()
