"""Chat Completions and Responses through the local CLI and offline upstream."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from mock_model import start_mock
from openai_compat import Adapter
from schema import DEEPSEEK_MODEL
from schema import Request as MessagesRequest

KEY = "user-a-test-key-123456789"
CHAT = "/v1/chat/completions"
RESPONSES = "/v1/responses"
FUNCTION = {
    "name": "get_order",
    "description": "Look up an order",
    "parameters": {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
    },
}
TOOLS_CHAT = [{"type": "function", "function": FUNCTION}]
TOOLS_RESPONSES = [{"type": "function", **FUNCTION}]
USER = {"role": "user", "content": "lookup order 42"}


class ProtocolTests(unittest.TestCase):
    def test_large_system_and_developer_content_stays_in_a_private_cli_file(self):
        from runtime import Slot

        instructions = "private marker\r\n" + "文" * 32_000
        expected = instructions + "\n\nKeep this suffix"
        chat = {
            "messages": [
                {"role": "system", "content": instructions},
                {
                    "role": "developer",
                    "content": [{"type": "text", "text": "Keep this suffix"}],
                },
                USER,
            ],
        }
        response = {"instructions": expected, "input": USER["content"]}
        req = MessagesRequest(Adapter(CHAT, chat).body)
        self.assertEqual(req.system, expected)
        self.assertEqual(req.prompt, USER["content"])
        self.assertEqual(
            req.profile, MessagesRequest(Adapter(RESPONSES, response).body).profile
        )
        slot = Slot("test")
        self.addCleanup(slot.close)
        with (
            patch("runtime.shutil.which", return_value="/fixture/claude"),
            patch("runtime.Terminal", side_effect=InterruptedError) as launch,
            self.assertRaises(InterruptedError),
        ):
            slot.launch(req, "http://127.0.0.1:1", 5)
        cmd, _, env = launch.call_args.args
        path = Path(cmd[cmd.index("--system-prompt-file") + 1])
        self.assertEqual(path.read_bytes(), expected.encode())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("private marker", " ".join([*cmd, *env.values()]))
        slot.close()
        self.assertFalse(path.exists())

    def test_effort_matches_messages_without_changing_prompt_tools_or_model(self):
        chat = {
            "messages": [{"role": "developer", "content": "Order helper"}, USER],
            "tools": TOOLS_CHAT,
            "model": "opus",
        }
        responses = {
            "input": USER["content"],
            "instructions": "Order helper",
            "tools": TOOLS_RESPONSES,
            "model": "opus",
        }
        plain = Adapter(CHAT, chat).body
        self.assertNotIn("output_config", plain)
        profiles = set()
        for level in ("low", "medium", "high", "xhigh", "max"):
            with self.subTest(level=level):
                native = {**plain, "output_config": {"effort": level}}
                a = Adapter(CHAT, {**chat, "reasoning_effort": level})
                b = Adapter(RESPONSES, {**responses, "reasoning": {"effort": level}})
                self.assertEqual(a.body, native)
                self.assertEqual(b.body, native)
                req = MessagesRequest(native)
                self.assertEqual(req.effort, level)
                profiles.add(req.profile)
        self.assertEqual(len(profiles), 5)
        self.assertNotIn(MessagesRequest(plain).profile, profiles)

    def test_effort_aliases_must_agree_and_null_preserves_the_default(self):
        request = {"input": "hello"}
        equal = {
            **request,
            "reasoning_effort": "high",
            "effort": "high",
            "reasoning": {"effort": "high", "summary": "auto"},
            "output_config": {"effort": "high"},
        }
        self.assertEqual(
            Adapter(RESPONSES, equal).body["output_config"], {"effort": "high"}
        )
        for changed in (
            {"reasoning_effort": "low"},
            {"effort": "max"},
            {"reasoning": {"effort": "medium"}},
            {"output_config": {"effort": "low"}},
        ):
            with (
                self.subTest(changed=changed),
                self.assertRaisesRegex(ValueError, "Conflicting"),
            ):
                Adapter(RESPONSES, {**equal, **changed})
        empty = {**request, "reasoning_effort": None, "reasoning": {"effort": None}}
        self.assertEqual(
            Adapter(RESPONSES, empty).body, Adapter(RESPONSES, request).body
        )

    def test_effort_reaches_cli_without_changing_deepseek_thinking_policy(self):
        from runtime import Slot

        for deepseek in (False, True):
            with self.subTest(deepseek=deepseek):
                model = DEEPSEEK_MODEL if deepseek else "sonnet"
                body = {"model": model, "messages": [USER], "reasoning_effort": "high"}
                req = MessagesRequest(Adapter(CHAT, body).body, deepseek=deepseek)
                slot = Slot("test")
                self.addCleanup(slot.close)
                with (
                    patch("runtime.shutil.which", return_value="/fixture/claude"),
                    patch("runtime.Terminal", side_effect=InterruptedError) as launch,
                    self.assertRaises(InterruptedError),
                ):
                    slot.launch(
                        req,
                        None if deepseek else "http://127.0.0.1:1",
                        15,
                        "fake-test-token" if deepseek else None,
                    )
                cmd, _, env = launch.call_args.args
                self.assertEqual(cmd.count("--effort"), 1)
                self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
                self.assertEqual(
                    cmd[cmd.index("--model") + 1], model + ("[1m]" if deepseek else "")
                )
                if deepseek:
                    extra = json.loads(env["CLAUDE_CODE_EXTRA_BODY"])
                    self.assertEqual(extra["thinking"], {"type": "disabled"})

    def test_matching_conversations(self):
        chat = Adapter(
            CHAT,
            {
                "messages": [{"role": "developer", "content": "Order helper"}, USER],
                "tools": TOOLS_CHAT,
            },
        )
        resp = Adapter(
            RESPONSES,
            {
                "instructions": "Order helper",
                "input": USER["content"],
                "tools": TOOLS_RESPONSES,
            },
        )
        self.assertEqual(chat.body, resp.body)
        self.assertEqual(chat.body["tools"][0]["input_schema"], FUNCTION["parameters"])

    def test_incompatible_requests(self):
        for body in (
            {"input": "one", "previous_response_id": "resp_X"},
            {
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_image", "image_url": "https://example.org"}
                        ],
                    }
                ]
            },
            {
                "input": [
                    {
                        "type": "function_call",
                        "name": "f",
                        "arguments": "[]",
                        "call_id": "x",
                    }
                ]
            },
        ):
            with self.subTest(body=body), self.assertRaises((TypeError, ValueError)):
                Adapter(RESPONSES, body)

    def test_filtered_indices_and_arguments(self):
        source = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 4}}},
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {"type": "text", "text": "ok"},
            },
            {"type": "content_block_stop", "index": 1},
            {
                "type": "content_block_start",
                "index": 3,
                "content_block": {
                    "type": "tool_use",
                    "name": "a",
                    "id": "toolu_1",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 3,
                "delta": {"type": "input_json_delta", "partial_json": "{}"},
            },
            {"type": "content_block_stop", "index": 3},
            {
                "type": "message_delta",
                "usage": {"output_tokens": 3},
                "delta": {"stop_reason": "tool_use"},
            },
            {"type": "message_stop"},
        ]
        resp = Adapter(RESPONSES, {"input": "hi"})
        events = [data for e in source for name, data in resp.events(e)]
        final = events[-1]["response"]
        self.assertEqual(final["usage"]["total_tokens"], 7)
        self.assertEqual(final["output"][1]["call_id"], "toolu_1")
        self.assertEqual(events[2]["item"]["content"], [])
        self.assertEqual(final["output"][0]["content"][0]["text"], "ok")
        self.assertEqual(
            [
                e["output_index"]
                for e in events
                if e["type"] == "response.output_item.done"
            ],
            [0, 1],
        )
        chat = Adapter(CHAT, {"messages": [USER]})
        chunks = [data for e in source for name, data in chat.events(e)]
        self.assertEqual(chunks[2]["choices"][0]["delta"]["tool_calls"][0]["index"], 0)
        self.assertEqual(chunks[-3]["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(chunks[-2]["choices"], [])
        self.assertIn("usage", chunks[-2])
        self.assertEqual(chunks[-1], "[DONE]")


def _events(blocks, stop="end_turn"):
    """Split input JSON and citations as they arrive from the CLI."""
    yield {
        "type": "message_start",
        "message": {"usage": {"input_tokens": 3, "cache_read_input_tokens": 5}},
    }
    for i, block in enumerate(blocks):
        item = block.copy()
        deltas = []
        if item["type"] in ("server_tool_use", "tool_use") and item.get("input"):
            data = json.dumps(item["input"])
            item["input"] = {}
            deltas.extend(
                {"type": "input_json_delta", "partial_json": p}
                for p in (data[:3], data[3:])
            )
        if item["type"] == "text":
            deltas.append({"type": "text_delta", "text": item["text"]})
            item["text"] = ""
            deltas.extend(
                {"type": "citations_delta", "citation": c}
                for c in item.pop("citations", [])
            )
        yield {"type": "content_block_start", "index": i, "content_block": item}
        for d in deltas:
            yield {"type": "content_block_delta", "index": i, "delta": d}
        yield {"type": "content_block_stop", "index": i}
    yield {
        "type": "message_delta",
        "delta": {"stop_reason": stop},
        "usage": {"output_tokens": 4},
    }
    yield {"type": "message_stop"}


def _stream(path, body, blocks, stop="end_turn"):
    adapter = Adapter(path, {**body, "stream": True})
    return [
        value for event in _events(blocks, stop) for _, value in adapter.events(event)
    ]


def _tool_results(path):
    return [
        {"role": "tool", "tool_call_id": name, "content": name}
        if path == CHAT
        else {"type": "function_call_output", "call_id": name, "output": name}
        for name in ("toolu_x", "toolu_y")
    ]


class ExtendedProtocolTests(unittest.TestCase):
    def test_vm2api_chat_has_one_usage_chunk_after_finish_before_done(self):
        for options in ({}, {"include_usage": True}, {"include_usage": False}):
            with self.subTest(options=options):
                req = {"messages": [USER]}
                if options:
                    req["stream_options"] = options
                stream = _stream(CHAT, req, [{"type": "text", "text": "ok"}])
                self.assertEqual(stream[-1], "[DONE]")
                self.assertEqual(stream[-3]["choices"][0]["finish_reason"], "stop")
                self.assertEqual(stream[-2]["choices"], [])
                self.assertEqual(stream[-2]["usage"]["completion_tokens"], 4)
                self.assertEqual(
                    stream[-2]["usage"]["prompt_tokens_details"], {"cached_tokens": 5}
                )
                uncached = Adapter(CHAT, req).response({"content": []})["usage"]
                self.assertNotIn("prompt_tokens_details", uncached)
                for frame in stream[:-2]:
                    self.assertNotIn("usage", frame)
                    self.assertNotIn("logprobs", frame["choices"][0])
                    self.assertEqual(frame["id"], stream[-2]["id"])

    def test_responses_text_wire_and_nondefault_options(self):
        simple = {"input": "hi"}
        events = _stream(RESPONSES, simple, [{"type": "text", "text": "hello"}])
        fields = {"object", "id", "status", "output", "model", "created_at"}
        self.assertEqual(set(events[0]["response"]), fields)
        self.assertEqual(set(events[-1]["response"]), fields | {"usage"})
        self.assertEqual(
            events[-1]["response"]["usage"]["input_tokens_details"],
            {"cached_tokens": 5},
        )
        explicit = {
            "instructions": "Test",
            "metadata": {"scope": "local"},
            "max_output_tokens": 32,
            "store": False,
            "parallel_tool_calls": False,
        }
        response = Adapter(RESPONSES, {**simple, **explicit}).response({"content": []})
        self.assertEqual({name: response[name] for name in explicit}, explicit)

    def test_adjacent_user_messages_reach_the_shared_explicit_session_guard(self):
        for path, key in ((CHAT, "messages"), (RESPONSES, "input")):
            with self.subTest(path=path):
                turns = [USER, {"role": "user", "content": "separate message"}]
                body = Adapter(path, {key: turns}).body
                self.assertEqual(
                    [m["role"] for m in body["messages"]], ["user", "user"]
                )
                self.assertTrue(MessagesRequest(body).joined_last_user)
                parts = [{"type": "text", "text": s} for s in ("one", "two")]
                body = Adapter(path, {key: [{"role": "user", "content": parts}]}).body
                self.assertFalse(MessagesRequest(body).joined_last_user)
        flat = [{"type": "input_text", "text": s} for s in ("one", "two")]
        request = MessagesRequest(Adapter(RESPONSES, {"input": flat}).body)
        self.assertFalse(request.joined_last_user)
        self.assertEqual(request.prompt, "onetwo")

    def test_tool_results_do_not_count_as_or_hide_user_turns(self):
        for path, key in ((CHAT, "messages"), (RESPONSES, "input")):
            results = _tool_results(path)
            for index in range(3):
                batch = [*results[:index], USER, *results[index:]]
                for second in (False, True):
                    with self.subTest(path=path, index=index, second=second):
                        items = [*batch, USER] if second else batch
                        body = Adapter(path, {key: items}).body
                        groups = [
                            [b["type"] for b in message["content"]]
                            for message in body["messages"]
                        ]
                        self.assertEqual(groups.count(["text"]), 2 if second else 1)
                        if index != 1:
                            self.assertIn(["tool_result", "tool_result"], groups)
                        req = MessagesRequest(body, per_turn_system=True)
                        self.assertIs(req.joined_last_user, second)
                        self.assertEqual(list(req.results), ["toolu_x", "toolu_y"])
                        if not second:
                            self.assertEqual(
                                req.prompt, [{"type": "text", "text": USER["content"]}]
                            )

    def test_late_developer_and_system_text_remain_ordered_turn_context(self):
        for path, key in ((CHAT, "messages"), (RESPONSES, "input")):
            tool = (
                {"role": "tool", "tool_call_id": "toolu_x", "content": "ok"}
                if path == CHAT
                else {
                    "type": "function_call_output",
                    "call_id": "toolu_x",
                    "output": "ok",
                }
            )
            for first in (USER, tool):
                with self.subTest(path=path, first=first):
                    prefix = [
                        {"role": "system", "content": "first"},
                        {"role": "developer", "content": "second"},
                    ]
                    suffix = [
                        {
                            "role": "developer",
                            "content": [
                                {"type": "text", "text": "late"},
                                {"type": "text", "text": " instruction"},
                            ],
                        },
                        {"role": "system", "content": "last"},
                    ]
                    body = Adapter(path, {key: [*prefix, first, *suffix]}).body
                    self.assertEqual(body["system"], "first\n\nsecond")
                    self.assertEqual(body["messages"][0]["role"], "user")
                    self.assertEqual(
                        body["messages"][1:],
                        [
                            {"role": "system", "content": text, "output_config": {}}
                            for text in ("late instruction", "last")
                        ],
                    )
                    for native in (False, True):
                        req = MessagesRequest(
                            body, native_cache=native, per_turn_system=True
                        )
                        self.assertEqual(req.system, "first\n\nsecond")
                        self.assertEqual(
                            [part["text"] for part in req.messages[-1]["content"][-2:]],
                            [
                                f"<system-reminder>\n{text}\n</system-reminder>"
                                for text in ("late instruction", "last")
                            ],
                        )
            for invalid in (
                "",
                "  ",
                [],
                [{"type": "input_image", "image_url": "invalid"}],
            ):
                with (
                    self.subTest(path=path, invalid=invalid),
                    self.assertRaises(ValueError),
                ):
                    Adapter(
                        path, {key: [USER, {"role": "developer", "content": invalid}]}
                    )

    def test_empty_response_text_with_sibling_calls_replays_json_and_sse(self):
        calls = [
            {
                "type": "tool_use",
                "id": f"toolu_{n}",
                "name": "get_order",
                "input": {"id": str(n)},
            }
            for n in (1, 2)
        ]
        body = {"input": [USER], "tools": TOOLS_RESPONSES}
        empty = {"type": "text", "text": ""}
        results = [
            {"type": "function_call_output", "call_id": call["id"], "output": "ok"}
            for call in reversed(calls)
        ]
        for index in (0, 1, 2):
            blocks = [*calls[:index], empty, *calls[index:]]
            message = {"content": blocks, "stop_reason": "tool_use"}
            direct = Adapter(RESPONSES, body).response(message)
            stream = _stream(RESPONSES, body, blocks, "tool_use")[-1]["response"]
            for response in (direct, stream):
                with self.subTest(index=index, stream=response is stream):
                    history = [USER, *response["output"], *results]
                    adapted = Adapter(RESPONSES, {**body, "input": history})
                    request = MessagesRequest(adapted.body)
                    self.assertEqual(request.messages[1]["content"], calls)
                    self.assertEqual(list(request.results), ["toolu_2", "toolu_1"])
                    self.assertFalse(request.joined_last_user)

    def test_tool_batch_preserves_user_and_developer_text_outside_results(self):
        calls = [
            {
                "type": "tool_use",
                "id": name,
                "name": "get_order",
                "input": {"id": name},
            }
            for name in ("toolu_x", "toolu_y")
        ]
        for path, key in ((CHAT, "messages"), (RESPONSES, "input")):
            tools = TOOLS_CHAT if path == CHAT else TOOLS_RESPONSES
            message = {"content": calls, "stop_reason": "tool_use"}
            reply = Adapter(path, {key: [USER], "tools": tools}).response(message)
            echo = [reply["choices"][0]["message"]] if path == CHAT else reply["output"]
            history = [USER, *echo]
            results = _tool_results(path)
            messages = [
                results[0],
                {"role": "developer", "content": "context"},
                {"role": "user", "content": "next"},
                results[1],
            ]
            cases = ((True, []), (False, []), (True, history), (False, history))
            for native, prior in cases:
                with self.subTest(path=path, native=native, full=bool(prior)):
                    body = Adapter(
                        path, {key: [*prior, *messages], "tools": tools}
                    ).body
                    req = MessagesRequest(
                        body, native_cache=native, per_turn_system=True
                    )
                    self.assertFalse(req.joined_last_user)
                    self.assertFalse(req.system)
                    self.assertEqual(list(req.results), ["toolu_x", "toolu_y"])
                    for name, result in req.results.items():
                        self.assertEqual(
                            result["content"], [{"type": "text", "text": name}]
                        )
                    self.assertEqual(
                        [b["text"] for b in req.prompt],
                        ["next", "<system-reminder>\ncontext\n</system-reminder>"],
                    )

    def test_empty_echo_cannot_join_turns_or_create_a_user_message(self):
        empty = {"role": "assistant", "content": [{"type": "output_text", "text": ""}]}
        for items in ([USER, empty, USER], [USER, empty], [{**empty, "role": "user"}]):
            with (
                self.subTest(items=items),
                self.assertRaisesRegex(ValueError, "Missing message content"),
            ):
                Adapter(RESPONSES, {"input": items})
        with self.assertRaisesRegex(ValueError, "Missing message content"):
            Adapter(CHAT, {"messages": [USER, empty, USER]})

    def test_mixed_content_preserves_order_across_all_input_shapes(self):
        image = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="
        file = {
            "filename": "paper.pdf",
            "file_data": "data:application/pdf;base64,JVBERi0xLjcKJSVFT0YK",
        }
        chat = [
            {"type": "text", "text": "before"},
            {"type": "image_url", "image_url": {"url": image, "detail": "auto"}},
            {"type": "file", "file": file},
            {"type": "text", "text": "after"},
        ]
        response = [
            {"type": "input_text", "text": "before"},
            {"type": "input_image", "image_url": image},
            {"type": "input_file", **file},
            {"type": "input_text", "text": "after"},
        ]
        messages = [{"role": "user", "content": chat}]
        expected = Adapter(CHAT, {"messages": messages}).body
        blocks = expected["messages"][0]["content"]
        self.assertEqual(
            [x["type"] for x in blocks], ["text", "image", "document", "text"]
        )
        self.assertEqual(blocks[2]["title"], "paper.pdf")
        self.assertEqual(MessagesRequest(expected).prompt, blocks)
        with self.assertRaisesRegex(ValueError, "text only"):
            MessagesRequest(expected, deepseek=True)
        for item in (
            {"messages": messages},
            {"input": response},
            {"input": [{"role": "user", "content": response}]},
        ):
            self.assertEqual(Adapter(RESPONSES, item).body, expected)
        self.assertEqual(
            Adapter(RESPONSES, {"input": [response[1]]}).body["messages"][0]["content"],
            [blocks[1]],
        )

    def test_text_tool_results_keep_line_boundaries_and_empty_blocks(self):
        for path, key, field in (
            (CHAT, "messages", "content"),
            (RESPONSES, "input", "output"),
        ):
            result = _tool_results(path)[0]
            for source, expected in (
                ("one\ntwo", "one\ntwo"),
                ([], ""),
                ([{"type": "text", "text": ""}], ""),
                ([{"type": "text", "text": t} for t in ("one", "two")], "one\ntwo"),
                (
                    [
                        {"type": "input_text", "text": ""},
                        {"type": "output_text", "text": "one\n"},
                        {"type": "text", "text": ""},
                        {"type": "text", "text": "三"},
                        {"type": "text", "text": ""},
                    ],
                    "\none\n\n\n三\n",
                ),
                (["one", {"text": ""}, {"type": "", "text": "三"}], "one\n\n三"),
            ):
                with self.subTest(path=path, source=source):
                    reply = {**result, field: source, "is_error": True}
                    req = MessagesRequest(Adapter(path, {key: [reply]}).body)
                    self.assertEqual(
                        req.results["toolu_x"],
                        {
                            "content": [{"type": "text", "text": expected}],
                            "isError": True,
                        },
                    )
                    self.assertEqual(req.messages[0]["content"][0]["content"], expected)

            for invalid in (
                {"type": "text", "text": None},
                {"type": "text", "text": "", "cache_control": {"type": "ephemeral"}},
                {"type": "tool_reference", "text": "ignored"},
            ):
                with (
                    self.subTest(path=path, invalid=invalid),
                    self.assertRaises(ValueError),
                ):
                    Adapter(path, {key: [{**result, field: [invalid]}]})

    def test_tool_history_matches_joined_lines_but_not_flattened_text(self):
        for path, key, field, tools in (
            (CHAT, "messages", "content", TOOLS_CHAT),
            (RESPONSES, "input", "output", TOOLS_RESPONSES),
        ):
            result = _tool_results(path)[0]
            call = {
                "type": "tool_use",
                "id": "toolu_x",
                "name": "get_order",
                "input": {"id": "42"},
            }
            body = {key: [USER], "tools": tools}
            response = Adapter(path, body).response(
                {"content": [call], "stop_reason": "tool_use"}
            )
            echo = (
                [response["choices"][0]["message"]]
                if path == CHAT
                else response["output"]
            )
            lines = [{"type": "text", "text": t} for t in ("one", "", "two")]
            histories = []
            for value in (lines, "one\n\ntwo", "onetwo"):
                prior = [USER, *echo, {**result, field: value}]
                turns = [*prior, {"role": "assistant", "content": "done"}, USER]
                adapter = Adapter(path, {**body, key: turns})
                req = MessagesRequest(adapter.body, per_turn_system=True)
                histories.append(req.messages)
            self.assertEqual(histories[0], histories[1])
            self.assertNotEqual(histories[0], histories[2])

    def test_tool_results_preserve_text_and_inline_images(self):
        img = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="
        chat = {
            "messages": [
                {
                    "role": "tool",
                    "tool_call_id": "toolu_x",
                    "content": [
                        {"type": "text", "text": "photo"},
                        {"type": "image_url", "image_url": {"url": img}},
                    ],
                }
            ]
        }
        resp = {
            "input": [
                {
                    "type": "function_call_output",
                    "call_id": "toolu_x",
                    "output": [
                        {"type": "input_text", "text": "photo"},
                        {"type": "input_image", "image_url": img},
                    ],
                }
            ]
        }
        a = Adapter(CHAT, chat).body
        self.assertEqual(a, Adapter(RESPONSES, resp).body)
        tool = a["messages"][0]["content"][0]
        self.assertEqual(
            (tool["type"], tool["tool_use_id"]), ("tool_result", "toolu_x")
        )
        self.assertEqual([p["type"] for p in tool["content"]], ["text", "image"])
        text, image = MessagesRequest(a).results["toolu_x"]["content"]
        self.assertEqual(text, {"type": "text", "text": "photo"})
        self.assertEqual(image["mimeType"], "image/gif")
        self.assertEqual(image["data"], img.split(",", 1)[1])

    def test_json_schema_effort_and_generation_options(self):
        nested = {"type": "object", "properties": {"name": {"type": "string"}}}
        schema = {
            "type": "object",
            "properties": {"items": {"type": "array", "items": nested}},
            "additionalProperties": True,
        }
        fmt = {"name": "places", "schema": schema, "strict": True}
        opts = {
            "temperature": 0,
            "top_p": 0.75,
            "top_k": 9,
            "cache_control": {"type": "ephemeral"},
            "service_tier": "standard_only",
            "inference_geo": "us",
            "speed": "standard",
            "thinking": {"type": "disabled"},
        }
        a = Adapter(
            CHAT,
            {
                "messages": [USER],
                **opts,
                "max_completion_tokens": 1024,
                "response_format": {"type": "json_schema", "json_schema": fmt},
                "stop": "END",
                "reasoning_effort": "high",
            },
        )
        b = Adapter(
            RESPONSES,
            {
                "input": [USER],
                **opts,
                "max_output_tokens": 1024,
                "text": {"format": {"type": "json_schema", **fmt}},
                "stop_sequences": ["END"],
                "reasoning": {"effort": "high"},
            },
        )
        self.assertEqual(a.body, b.body)
        self.assertEqual({k: a.body[k] for k in opts}, opts)
        self.assertEqual(a.body["stop_sequences"], ["END"])
        self.assertEqual(a.body["output_config"]["effort"], "high")
        got = a.body["output_config"]["format"]["schema"]
        self.assertIs(got["additionalProperties"], True)
        self.assertIs(
            got["properties"]["items"]["items"]["additionalProperties"], False
        )
        self.assertNotIn("additionalProperties", nested)
        native = MessagesRequest(a.body)
        self.assertEqual(native.effort, "high")
        extra = json.loads(native.extra)
        self.assertEqual({k: extra[k] for k in opts}, opts)
        self.assertEqual(extra["output_config"]["format"]["schema"], got)
        self.assertEqual(extra["stop_sequences"], ["END"])
        plain = Adapter(
            CHAT, {"messages": [USER], "response_format": {"type": "json_object"}}
        )
        self.assertEqual(
            plain.body["output_config"]["format"],
            {"type": "json_schema", "schema": {"type": "object"}},
        )

    def test_output_budget_preserves_format_and_effort(self):
        output = {
            "effort": "high",
            "task_budget": {"type": "tokens", "total": 10000, "remaining": 5000},
            "format": {"type": "json_schema", "schema": {"type": "object"}},
        }
        a = Adapter(CHAT, {"messages": [USER], "output_config": output})
        b = Adapter(RESPONSES, {"input": [USER], "output_config": output})
        self.assertEqual(a.body["output_config"], output)
        self.assertEqual(a.body, b.body)
        native = MessagesRequest(a.body)
        self.assertEqual(native.effort, "high")
        wire = json.loads(native.extra)["output_config"]
        self.assertEqual(wire["task_budget"], output["task_budget"])
        self.assertEqual(wire["format"], output["format"])
        invalid = {"task_budget": {"type": "tokens", "total": 1, "remaining": 2}}
        with self.assertRaisesRegex(ValueError, "task_budget"):
            MessagesRequest(
                Adapter(RESPONSES, {"input": "hi", "output_config": invalid}).body
            )

    def test_structured_response_alias_echoes_effective_text_format(self):
        fmt = {"type": "json_schema", "name": "count", "schema": {"type": "object"}}
        opts = (
            {
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "count", "schema": fmt["schema"]},
                }
            },
            {"output_config": {"format": fmt}},
            {"text": {"format": fmt}},
        )
        for opt in opts:
            body = {"input": "test", **opt}
            message = {"type": "text", "text": "{}"}
            reply = Adapter(RESPONSES, body).response({"content": [message]})
            stream = _stream(RESPONSES, body, [message])
            for response in (reply, stream[0]["response"], stream[-1]["response"]):
                self.assertEqual(response["text"], {"format": fmt})

    def test_vm2api_direct_schema_works_as_an_alias_without_losing_its_type(self):
        raw = {"type": "object", "properties": {"answer": {"type": "number"}}}
        fmt = {"type": "json_schema", "json_schema": raw}
        a = Adapter(RESPONSES, {"input": "hi", "response_format": fmt})
        b = Adapter(CHAT, {"messages": [USER], "response_format": fmt})
        for adapted in (a, b):
            schema = adapted.body["output_config"]["format"]["schema"]
            self.assertEqual(schema, {**raw, "additionalProperties": False})
        self.assertEqual(a.response({"content": []})["text"]["format"]["schema"], raw)

    def test_structured_text_is_one_json_item_even_across_a_hosted_search(self):
        head, tail = '{"answer":', "42}"
        url = "https://example.org/article"
        blocks = [
            {"type": "text", "text": head},
            {
                "type": "server_tool_use",
                "name": "web_search",
                "id": "srv_1",
                "input": {"query": "example"},
            },
            {"type": "web_search_tool_result", "tool_use_id": "srv_1", "content": []},
            {
                "type": "text",
                "text": tail,
                "citations": [{"url": url, "title": "Source"}],
            },
        ]
        body = {
            "input": "hi",
            "tools": [{"type": "web_search"}],
            "text": {"format": {"type": "json_object"}},
        }
        final = Adapter(RESPONSES, body).response(
            {"content": blocks, "stop_reason": "end_turn"}
        )
        streamed = _stream(RESPONSES, body, blocks)
        for result in (final, streamed[-1]["response"]):
            action, message = result["output"]
            self.assertEqual(action["type"], "web_search_call")
            (text,) = message["content"]
            self.assertEqual(json.loads(text["text"]), {"answer": 42})
            (ref,) = text["annotations"]
            self.assertEqual(
                (ref["url"], ref["start_index"], ref["end_index"]),
                (url, len(head), len(head + tail)),
            )
        self.assertEqual(
            [e["delta"] for e in streamed if e["type"] == "response.output_text.delta"],
            [head, tail],
        )
        self.assertEqual(
            [e["text"] for e in streamed if e["type"] == "response.output_text.done"],
            [head + tail],
        )

    def test_tool_preambles_are_not_structured_answers(self):
        blocks = [
            {"type": "text", "text": "Looking up the order."},
            {
                "type": "tool_use",
                "id": "toolu_abc",
                "name": "get_order",
                "input": {"id": "42"},
            },
        ]
        msg = {"content": blocks, "stop_reason": "tool_use"}
        fmt = {"type": "json_object"}
        chat = {"messages": [USER], "tools": TOOLS_CHAT, "response_format": fmt}
        reply = Adapter(CHAT, chat).response(msg)["choices"][0]["message"]
        self.assertIsNone(reply["content"])
        self.assertEqual(reply["tool_calls"][0]["id"], "toolu_abc")
        stream = _stream(CHAT, chat, blocks, "tool_use")
        self.assertNotIn("Looking up", json.dumps(stream))
        self.assertEqual(stream[-3]["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(stream[-2]["choices"], [])
        self.assertIn("usage", stream[-2])
        # The next turn can still be linked by its publicly visible call.
        history = [
            USER,
            reply,
            {"role": "tool", "tool_call_id": "toolu_abc", "content": "ok"},
        ]
        replay = Adapter(CHAT, {**chat, "messages": history})
        self.assertEqual(replay.body["messages"][1]["content"], blocks[1:])
        opts = {"input": [USER], "tools": TOOLS_RESPONSES, "text": {"format": fmt}}
        result = Adapter(RESPONSES, opts).response(msg)
        events = _stream(RESPONSES, opts, blocks, "tool_use")
        added = next(
            e["item"] for e in events if e["type"] == "response.output_item.added"
        )
        self.assertEqual(added["phase"], "commentary")
        for r in (result, events[-1]["response"]):
            preface, fn = r["output"]
            self.assertEqual(preface["phase"], "commentary")
            self.assertEqual(preface["content"][0]["text"], blocks[0]["text"])
            self.assertEqual(fn["call_id"], "toolu_abc")

    def test_truncated_structured_reply_preserves_partial_text_and_incomplete_status(
        self,
    ):
        raw = '{"answer":'
        blocks = [{"type": "text", "text": raw}]
        body = {"input": "hello", "text": {"format": {"type": "json_object"}}}
        reply = Adapter(RESPONSES, body).response(
            {"content": blocks, "stop_reason": "max_tokens"}
        )
        events = _stream(RESPONSES, body, blocks, "max_tokens")
        self.assertEqual(events[-1]["type"], "response.incomplete")
        for result in (reply, events[-1]["response"]):
            self.assertEqual(
                result["incomplete_details"], {"reason": "max_output_tokens"}
            )
            (message,) = result["output"]
            self.assertEqual(message["status"], "incomplete")
            self.assertEqual(message["content"][0]["text"], raw)
            self.assertEqual(message["phase"], "commentary")

    def test_structured_chat_refusal_never_becomes_a_json_delta(self):
        body = {"messages": [USER], "response_format": {"type": "json_object"}}
        blocks = [{"type": "text", "text": "Request declined."}]
        msg = {"content": blocks, "stop_reason": "refusal"}
        reply = Adapter(CHAT, body).response(msg)["choices"][0]
        self.assertEqual(reply["finish_reason"], "content_filter")
        self.assertIsNone(reply["message"]["content"])
        self.assertEqual(reply["message"]["refusal"], blocks[0]["text"])
        chunks = _stream(CHAT, body, blocks, "refusal")
        deltas = [c["choices"][0]["delta"] for c in chunks[:-2]]
        self.assertFalse(any("content" in d for d in deltas))
        self.assertEqual(
            "".join(d.get("refusal", "") for d in deltas), blocks[0]["text"]
        )
        replay = Adapter(CHAT, {**body, "messages": [USER, reply["message"], USER]})
        self.assertEqual(replay.body["messages"][1]["content"], blocks)

    def test_structured_stream_drops_staged_text_on_error(self):
        a = Adapter(
            RESPONSES,
            {
                "input": "hi",
                "stream": True,
                "text": {"format": {"type": "json_object"}},
            },
        )
        events = list(_events([{"type": "text", "text": "invalid result"}]))
        failure = {
            "type": "error",
            "error": {"type": "server_error", "message": "Invalid contract"},
        }
        output = [
            item for event in [*events[:-2], failure] for _, item in a.events(event)
        ]
        self.assertEqual(
            [e["type"] for e in output],
            ["response.created", "response.in_progress", "error"],
        )
        self.assertNotIn("invalid result", json.dumps(output))

    def test_named_auto_required_and_none_with_strict(self):
        for token, expected in (
            ("auto", "auto"),
            ("none", "none"),
            ("required", "any"),
            ("any", "any"),
        ):
            b = Adapter(
                CHAT,
                {
                    "messages": [USER],
                    "tools": TOOLS_CHAT,
                    "tool_choice": token,
                    "parallel_tool_calls": False,
                },
            ).body
            self.assertEqual(b["tool_choice"]["type"], expected)
            self.assertEqual(
                "disable_parallel_tool_use" in b["tool_choice"], expected != "none"
            )
        for name in ("get_order", "none", "auto", "Bash"):
            fn = {**FUNCTION, "strict": True, "name": name}
            a = Adapter(
                CHAT,
                {
                    "messages": [USER],
                    "tools": [{"type": "function", "function": fn}],
                    "tool_choice": {"type": "function", "function": {"name": name}},
                },
            )
            b = Adapter(
                RESPONSES,
                {
                    "input": [USER],
                    "tools": [{"type": "function", **fn}],
                    "tool_choice": {"type": "function", "name": name},
                },
            )
            self.assertEqual(a.body, b.body)
            self.assertEqual(a.body["tool_choice"], {"type": "tool", "name": name})
            self.assertIs(a.body["tools"][0]["strict"], True)
            native = MessagesRequest(a.body)
            self.assertIn(name, native.strict)
            self.assertNotIn(name, native.hosted)
            options = json.loads(native.extra)
            self.assertEqual(options["tool_choice"]["name"], "mcp__slot__" + name)
            self.assertEqual(options["tools"][0]["name"], "mcp__slot__" + name)

    def test_compact_responses_keep_the_active_tool_contract_in_json_and_sse(self):
        body = {"input": "hi", "tools": TOOLS_RESPONSES, "tool_choice": "required"}
        block = {
            "type": "tool_use",
            "name": "get_order",
            "id": "toolu_test",
            "input": {"id": "42"},
        }
        for stream in (False, True):
            options = {**body, "stream": stream}
            original = Adapter(RESPONSES, options)
            compact = Adapter(RESPONSES, options, echo_catalog=False)
            self.assertEqual(compact.body, original.body)
            self.assertEqual(compact.declared_tools, original.declared_tools)
            if stream:
                frames = [
                    d
                    for event in _events([block], "tool_use")
                    for _, d in compact.events(event)
                ]
                replies = [d["response"] for d in frames if "response" in d]
                self.assertGreaterEqual(len(replies), 2)
            else:
                replies = [
                    compact.response({"content": [block], "stop_reason": "tool_use"})
                ]
            for reply in replies:
                self.assertNotIn("tools", reply)
                self.assertNotIn("tool_choice", reply)
            (call,) = replies[-1]["output"]
            self.assertEqual(
                (call["call_id"], call["name"]), ("toolu_test", "get_order")
            )
            self.assertEqual(json.loads(call["arguments"]), {"id": "42"})

    def test_choice_aliases_echo_in_responses_format(self):
        fn = {"type": "function", "name": "get_order"}
        for choice, public in (
            ("any", "required"),
            ({"type": "none"}, "none"),
            ("get_order", fn),
            ({"type": "tool", "name": "get_order"}, fn),
            ({"type": "function", "function": {"name": "get_order"}}, fn),
        ):
            req = {"input": "hi", "tools": TOOLS_RESPONSES, "tool_choice": choice}
            self.assertEqual(
                Adapter(RESPONSES, req).response({"content": []})["tool_choice"], public
            )
            self.assertEqual(
                _stream(RESPONSES, req, [])[-1]["response"]["tool_choice"], public
            )

    def test_openai_functions_are_immediate_without_toolsearch(self):
        for path, key, entry in (
            (CHAT, "messages", TOOLS_CHAT[0]),
            (RESPONSES, "input", TOOLS_RESPONSES[0]),
        ):
            base = {key: [USER], "tools": [entry]}
            ordinary = Adapter(path, base).body
            declarations = [{**entry, "defer_loading": flag} for flag in (True, False)]
            if path == CHAT:
                declarations.append(
                    {**entry, "function": {**FUNCTION, "defer_loading": True}}
                )
            for tool in declarations:
                with self.subTest(path=path, tool=tool):
                    body = Adapter(path, {**base, "tools": [tool]}).body
                    self.assertEqual(body, ordinary)
                    self.assertEqual(MessagesRequest(body).allowed_tools, {"get_order"})
            with self.assertRaisesRegex(ValueError, "defer_loading"):
                Adapter(path, {**base, "tools": [{**entry, "defer_loading": 1}]})
        with self.assertRaisesRegex(ValueError, "Conflicting tool defer_loading"):
            Adapter(
                CHAT,
                {
                    "messages": [USER],
                    "tools": [
                        {
                            **TOOLS_CHAT[0],
                            "defer_loading": False,
                            "function": {**FUNCTION, "defer_loading": True},
                        }
                    ],
                },
            )

    def test_responses_client_search_is_a_function_in_json_and_sse(self):
        search = {"type": "tool_search", "execution": "client"}
        body = {"input": [USER], "tools": [search]}
        adapter = Adapter(RESPONSES, body)
        query = {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        }
        self.assertEqual(
            adapter.body["tools"],
            [{"name": "tool_search", "description": "", "input_schema": query}],
        )
        call = {
            "type": "tool_use",
            "id": "toolu_search",
            "name": "tool_search",
            "input": {"query": "orders"},
        }
        direct = adapter.response({"content": [call], "stop_reason": "tool_use"})
        stream = _stream(RESPONSES, body, [call], "tool_use")[-1]["response"]
        for response in (direct, stream):
            (item,) = response["output"]
            self.assertEqual(item["type"], "function_call")
            self.assertEqual(item["name"], "tool_search")
            self.assertEqual(json.loads(item["arguments"]), call["input"])
            result = {
                "type": "function_call_output",
                "call_id": item["call_id"],
                "output": "get_order",
            }
            replay = Adapter(RESPONSES, {**body, "input": [USER, item, result]})
            req = MessagesRequest(replay.body)
            self.assertEqual(list(req.results), ["toolu_search"])
            self.assertEqual(list(req.tools), ["tool_search"])
            self.assertFalse(req.loaded_tools)
        for field in ("input_schema", "parameters"):
            tool = {**search, "name": "find", field: FUNCTION["parameters"]}
            custom = Adapter(RESPONSES, {**body, "tools": [tool]}).body["tools"][0]
            self.assertEqual(custom["name"], "find")
            self.assertEqual(custom["input_schema"], FUNCTION["parameters"])

    def test_additional_tools_merge_without_replacing_or_selecting_a_function(self):
        original = {**TOOLS_RESPONSES[0], "strict": True}
        duplicate = {**original, "description": "replacement", "strict": False}
        extra = {"type": "tool_search", "execution": "client"}
        first = {"type": "additional_tools", "tool": extra}
        repeated = {"type": "additional_tools", "tools": [duplicate, extra]}
        choice = {
            "type": "allowed_tools",
            "tools": [{"type": "function", "name": "tool_search"}],
        }
        body = {
            "input": [first, USER, repeated],
            "tools": [original],
            "tool_choice": choice,
        }
        before = json.dumps(body)
        adapter = Adapter(RESPONSES, body)
        direct = Adapter(
            RESPONSES, {**body, "input": [USER], "tools": [original, extra]}
        )
        self.assertEqual(adapter.body, direct.body)
        self.assertEqual(adapter.declared_tools, direct.declared_tools)
        self.assertEqual(json.dumps(body), before)
        self.assertNotIn("get_order", json.dumps(adapter.body))
        request = MessagesRequest(adapter.body, declared_tools=adapter.declared_tools)
        self.assertEqual(request.allowed_tools, {"tool_search"})
        self.assertIn("get_order", request.strict)
        self.assertNotIn("replacement", json.dumps(request.tools))
        self.assertTrue(
            MessagesRequest(
                Adapter(RESPONSES, {"input": [USER, first, USER]}).body
            ).joined_last_user
        )

    def test_additional_tools_reject_conflicts_invalid_shapes_and_excess(self):
        tool = {
            "type": "function",
            "name": "read",
            "parameters": {"type": "object", "x": True},
        }
        conflict = {**tool, "parameters": {"x": 1, "type": "object"}}
        for fields in (
            {"tools": [conflict]},
            {"tool": tool, "tools": [tool]},
            {"tools": []},
            {"tool": None},
            {"tool": {"type": "web_search"}},
            {"tool": {"type": "tool_search", "execution": "server"}},
            {"tool": tool, "content": "must not disappear"},
        ):
            item = {"type": "additional_tools", **fields}
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                Adapter(RESPONSES, {"input": [USER, item], "tools": [tool]})
        catalog = [{**tool, "name": f"read_{i}"} for i in range(256)]
        item = {"type": "additional_tools", "tool": tool}
        accepted = Adapter(RESPONSES, {"input": [USER, item], "tools": catalog[:255]})
        self.assertEqual(len(accepted.body["tools"]), 256)
        with self.assertRaisesRegex(ValueError, "limit 256"):
            Adapter(RESPONSES, {"input": [USER, item], "tools": catalog})
        group = {"type": "namespace", "name": "group", "tools": catalog}
        accepted = Adapter(RESPONSES, {"input": "ok", "tools": [group]})
        self.assertEqual(len(accepted.body["tools"]), 256)
        with self.assertRaisesRegex(ValueError, "limit 256"):
            Adapter(RESPONSES, {"input": "ok", "tools": [tool, group]})
        legacy = [{"name": f["name"], "parameters": f["parameters"]} for f in catalog]
        accepted = Adapter(CHAT, {"messages": [USER], "functions": legacy})
        self.assertEqual(len(accepted.body["tools"]), 256)
        with self.assertRaisesRegex(ValueError, "256 distinct"):
            Adapter(
                CHAT, {"messages": [USER], "functions": [*legacy, {"name": "extra"}]}
            )
        with self.assertRaisesRegex(ValueError, "additional_tools"):
            Adapter(CHAT, {"messages": [USER, item]})
        with self.assertRaisesRegex(ValueError, "Duplicate function"):
            Adapter(RESPONSES, {"input": [USER], "tools": [tool, tool]})

    def test_unsupported_search_events_do_not_turn_into_text_or_permissions(self):
        marker = "private-fixture-name"
        ref = {"type": "tool_reference", "tool_name": marker}
        chat, response = _tool_results(CHAT)[0], _tool_results(RESPONSES)[0]
        for path, key, item in (
            (CHAT, "messages", {**chat, "content": [ref]}),
            (RESPONSES, "input", {**response, "output": [ref]}),
            (
                RESPONSES,
                "input",
                {**response, "output": [{"type": "text", "text": "found"}, ref]},
            ),
            (RESPONSES, "input", {"type": "tool_search_call", "call_id": marker}),
            (RESPONSES, "input", {"type": "tool_search_output", "tools": [ref]}),
        ):
            with (
                self.subTest(path=path, item=item),
                self.assertRaisesRegex(ValueError, "tool_reference|tool_search") as exc,
            ):
                Adapter(path, {key: [USER, item]})
            self.assertNotIn(marker, str(exc.exception))
        for path, key in ((CHAT, "messages"), (RESPONSES, "input")):
            with self.assertRaisesRegex(ValueError, "tool_search"):
                Adapter(
                    path,
                    {
                        key: [USER],
                        "tools": [{"type": "tool_search", "execution": "server"}],
                    },
                )

    def test_allowed_tools_only_publish_requested_subset(self):
        keep = {"type": "function", "name": "get_order"}
        chat_tools = [
            *TOOLS_CHAT,
            {"type": "function", "function": {**FUNCTION, "name": "other"}},
        ]
        resp_tools = [
            *TOOLS_RESPONSES,
            {"type": "function", **FUNCTION, "name": "other"},
        ]
        mode = {
            "mode": "required",
            "tools": [{"type": "function", "function": {"name": "get_order"}}],
        }
        a = Adapter(
            CHAT,
            {
                "messages": [USER],
                "tools": chat_tools,
                "tool_choice": {"type": "allowed_tools", "allowed_tools": mode},
            },
        )
        b = Adapter(
            RESPONSES,
            {
                "input": [USER],
                "tools": resp_tools,
                "tool_choice": {
                    "type": "allowed_tools",
                    "mode": "required",
                    "tools": [keep],
                },
            },
        )
        self.assertEqual(a.body, b.body)
        self.assertEqual([t["name"] for t in a.body["tools"]], ["get_order"])
        self.assertEqual(a.body["tool_choice"], {"type": "any"})
        default = Adapter(RESPONSES, {"input": [USER], "tools": resp_tools})
        self.assertEqual(a.declared_tools, default.body["tools"])
        self.assertEqual(a.declared_tools, b.declared_tools)
        self.assertIsNone(default.declared_tools)
        self.assertNotIn("declared_tools", b.body)
        first = MessagesRequest(a.body, declared_tools=a.declared_tools)
        self.assertEqual(first.profile, MessagesRequest(default.body).profile)
        self.assertEqual(first.allowed_tools, {"get_order"})
        self.assertEqual(set(first.tools), {"get_order", "other"})
        self.assertEqual(
            [t["name"] for t in json.loads(first.extra)["tools"]],
            ["mcp__slot__get_order"],
        )

    def test_allowed_tools_keep_inactive_hosted_and_namespaced_declarations_private(
        self,
    ):
        tools = [
            {"type": "namespace", "name": "orders", "tools": TOOLS_RESPONSES},
            {"type": "web_search", "filters": {"allowed_domains": ["example.org"]}},
        ]
        choice = {
            "type": "allowed_tools",
            "mode": "auto",
            "tools": [{"type": "function", "namespace": "orders", "name": "get_order"}],
        }
        a = Adapter(RESPONSES, {"input": [USER], "tools": tools, "tool_choice": choice})
        b = Adapter(RESPONSES, {"input": [USER], "tools": tools})
        self.assertEqual(a.declared_tools, b.body["tools"])
        self.assertEqual(a.body["tools"], b.body["tools"][:1])
        self.assertEqual(a.body["tools"][0]["name"], "orders__get_order")
        self.assertNotIn("example.org", json.dumps(a.body))
        self.assertEqual(a.declared_tools[1]["name"], "web_search")

    def test_namespace_selection_and_replay_match(self):
        name = "g" * 64
        tools = [{"type": "namespace", "name": name, "tools": TOOLS_RESPONSES}]
        choice = {"type": "function", "namespace": name, "name": "get_order"}
        req = {"input": [USER], "tools": tools, "tool_choice": choice}
        adapter = Adapter(RESPONSES, req)
        alias = adapter.body["tools"][0]["name"]
        self.assertLessEqual(len(alias), 64)
        self.assertEqual(alias, adapter.body["tool_choice"]["name"])
        call = {
            "type": "tool_use",
            "id": "toolu_x",
            "name": alias,
            "input": {"id": "X"},
        }
        (reply,) = adapter.response({"stop_reason": "tool_use", "content": [call]})[
            "output"
        ]
        self.assertEqual((reply["namespace"], reply["name"]), (name, "get_order"))
        history = [
            USER,
            reply,
            {"type": "function_call_output", "call_id": "toolu_x", "output": "ok"},
        ]
        again = Adapter(RESPONSES, {**req, "input": history})
        self.assertEqual(again.body["messages"][1]["content"], [call])

    def test_metadata_echo_does_not_enter_prompt_or_tool_config(self):
        metadata = {"user_id": "local-tag", "label": "visible in response"}
        a = Adapter(
            RESPONSES,
            {"input": "hi", "metadata": metadata, "safety_identifier": "opaque"},
        )
        self.assertEqual(a.body["metadata"], {"user_id": "local-tag"})
        self.assertNotIn("visible in response", json.dumps(a.body))
        self.assertNotIn("opaque", json.dumps(a.body))
        native = MessagesRequest(a.body)
        self.assertTrue(native.scope)
        self.assertNotIn("local-tag", native.extra)
        self.assertNotIn("local-tag", native.prompt)
        self.assertEqual(a.response({"content": []})["metadata"], metadata)

    def test_embedded_function_arguments_are_finite_json_without_input_echo(self):
        for value in ("NaN", "1e999", "Infinity", "oops", "[" * 1250):
            item = {
                "type": "function_call",
                "name": "test",
                "call_id": "call_1",
                "arguments": '{"token":"private","n":' + value + "}",
            }
            with (
                self.subTest(value=value[:10]),
                self.assertRaisesRegex(ValueError, "Malformed JSON") as exc,
            ):
                Adapter(RESPONSES, {"input": [USER, item]})
            self.assertNotIn("private", str(exc.exception))

    def test_no_silent_loss_or_exposure_for_unsupported_options(self):
        marker = "never-repeat-this-key"
        for extra in (
            {"tool_choice": "not_declared"},
            {"tool_choice": {"type": "function", "name": "missing"}},
            {"tool_choice": {"type": "allowed_tools", "mode": "auto", "tools": []}},
            {
                "tools": [
                    {
                        "type": "mcp",
                        "server_url": "https://example.org",
                        "headers": {"secret": marker},
                    }
                ]
            },
            {"tools": [{"type": "function", **FUNCTION, "strict": 1}]},
            {"tools": [*TOOLS_RESPONSES, *TOOLS_RESPONSES]},
            {"tools": [{"type": "web_search", "external_web_access": False}]},
            {"tools": [{"type": "web_search", "filters": {"unknown": [marker]}}]},
            {"parallel_tool_calls": "false"},
            {
                "input": [
                    {
                        "role": "assistant",
                        "content": [{"type": "input_image", "image_url": marker}],
                    }
                ]
            },
            {"input": [{"type": "input_file", "file_url": marker}]},
            {"stream_options": {"include_usage": 1}},
            {"functions": [FUNCTION]},
            {"service_tier": "priority"},
            {"n": 2},
            {"logprobs": True},
            {"stop": [1]},
            {"max_output_tokens": 8, "max_tokens": 7},
            {"response_format": {"type": "json_schema", "json_schema": {}}},
            {
                "response_format": {"type": "json_object"},
                "text": {"format": {"type": "text"}},
            },
            {"seed": 1},
            {"api_key": marker},
            {marker: True},
        ):
            with (
                self.subTest(field=next(iter(extra))),
                self.assertRaises(ValueError) as exc,
            ):
                Adapter(
                    RESPONSES, {"input": "hello", "tools": TOOLS_RESPONSES, **extra}
                )
            self.assertNotIn(marker, str(exc.exception))

    def test_prompt_counters_split_cache_reads_and_writes_in_json_and_sse(self):
        usage = {
            "input_tokens": 3,
            "cache_read_input_tokens": 5,
            "cache_creation_input_tokens": 7,
            "output_tokens_details": {"thinking_tokens": 2},
        }
        for path, body, field in (
            (RESPONSES, {"input": "hi"}, "input_tokens"),
            (
                CHAT,
                {"messages": [USER], "stream_options": {"include_usage": True}},
                "prompt_tokens",
            ),
        ):
            reply = Adapter(path, body).response(
                {"content": [], "usage": {**usage, "output_tokens": 4}}
            )
            stream = Adapter(path, {**body, "stream": True})
            events = list(_events([]))
            events[0]["message"]["usage"] = usage
            chunks = [chunk for e in events for _, chunk in stream.events(e)]
            final = chunks[-2] if path == CHAT else chunks[-1]["response"]
            self.assertEqual(final["usage"], reply["usage"])
            self.assertEqual(final["usage"]["total_tokens"], 19)
            output = (
                "completion_tokens_details" if path == CHAT else "output_tokens_details"
            )
            self.assertEqual(final["usage"][output]["reasoning_tokens"], 2)
            self.assertEqual(final["usage"][field], 15)
            self.assertEqual(
                final["usage"][field + "_details"],
                {"cached_tokens": 5, "cache_write_tokens": 7},
            )

    def test_zero_argument_call_and_stop_mappings_match_json_and_sse(self):
        tool = {"type": "tool_use", "id": "toolu_zero", "name": "time", "input": {}}
        for reason, chat_finish, detail in (
            ("tool_use", "tool_calls", None),
            ("max_tokens", "length", "max_output_tokens"),
            ("refusal", "content_filter", "content_filter"),
            ("stop_sequence", "stop", None),
        ):
            blocks = [tool] if reason == "tool_use" else []
            msg = {
                "content": blocks,
                "stop_reason": reason,
                "usage": {
                    "input_tokens": 3,
                    "cache_read_input_tokens": 5,
                    "output_tokens": 4,
                },
            }
            chat = {"messages": [USER], "stream_options": {"include_usage": True}}
            result = Adapter(CHAT, chat).response(msg)
            chunks = _stream(CHAT, chat, blocks, reason)
            self.assertEqual(chunks[-2]["usage"], result["usage"])
            self.assertEqual(chunks[-3]["choices"][0]["finish_reason"], chat_finish)
            if reason == "refusal":
                self.assertEqual(
                    chunks[-3]["choices"][0]["delta"]["refusal"],
                    result["choices"][0]["message"]["refusal"],
                )
            if blocks:
                parts = [
                    call["function"].get("arguments", "")
                    for c in chunks[:-2]
                    for call in c["choices"][0]["delta"].get("tool_calls", [])
                ]
                self.assertEqual("".join(parts), "{}")
            resp = {"input": "hi"}
            final = _stream(RESPONSES, resp, blocks, reason)[-1]["response"]
            reply = Adapter(RESPONSES, resp).response(msg)
            self.assertEqual(final["usage"], reply["usage"])
            if detail:
                self.assertEqual(final["incomplete_details"], {"reason": detail})
            else:
                self.assertNotIn("incomplete_details", final)
            self.assertEqual(final["status"], reply["status"])


class WebProtocolTests(unittest.TestCase):
    def test_hosted_web_tools_translation_and_filters(self):
        a = Adapter(
            CHAT,
            {
                "messages": [USER],
                "web_search_options": {
                    "user_location": {
                        "type": "approximate",
                        "approximate": {"city": "上海"},
                    }
                },
            },
        )
        b = Adapter(
            RESPONSES,
            {
                "input": [USER],
                "tools": [
                    {
                        "type": "web_search_preview",
                        "user_location": {"type": "approximate", "city": "上海"},
                    }
                ],
            },
        )
        self.assertEqual(a.body, b.body)
        self.assertEqual(
            b.body["tools"][0],
            {
                "name": "web_search",
                "type": "web_search_20250305",
                "user_location": {"type": "approximate", "city": "上海"},
            },
        )
        config = {"type": "web_search", "filters": {"allowed_domains": ["example.com"]}}
        c = Adapter(
            RESPONSES,
            {"input": "hi", "tools": [config], "tool_choice": {"type": "web_search"}},
        )
        self.assertEqual(c.body["tools"][0]["allowed_domains"], ["example.com"])
        self.assertEqual(c.body["tool_choice"], {"type": "tool", "name": "web_search"})
        self.assertEqual(
            c.response({"content": []})["tool_choice"],
            {
                "type": "allowed_tools",
                "mode": "required",
                "tools": [{"type": "web_search"}],
            },
        )
        native = MessagesRequest(c.body)
        self.assertEqual(native.hosted, {"web_search"})
        self.assertNotIn("web_search", native.tools)
        self.assertEqual(json.loads(native.extra)["tool_choice"], c.body["tool_choice"])

    def test_web_record_cannot_merge_user_turns_or_inject_a_url(self):
        item = {
            "id": "ws_" + "0" * 32,
            "type": "web_search_call",
            "status": "completed",
        }
        with self.assertRaisesRegex(ValueError, "previous_response_id"):
            Adapter(RESPONSES, {"input": [USER, item, USER]})
        bad = [
            "javascript:x",
            "file:///x",
            "https://example.com:bad",
            "https://a:b@example.com",
        ]
        block = {
            "type": "text",
            "text": "sample",
            "citations": [{"url": u} for u in bad],
        }
        msg = Adapter(RESPONSES, {"input": [USER]}).response({"content": [block]})
        self.assertEqual(msg["output"][0]["content"][0]["annotations"], [])

    def test_search_citations_and_parallel_fetch_without_private_results(self):
        url = "https://example.org/search"
        hidden = "not-visible"
        citation = {
            "type": "web_search_result_location",
            "url": url,
            "title": "标题",
            "encrypted_index": hidden,
        }
        blocks = [
            {"type": "text", "text": "甲"},
            {
                "type": "server_tool_use",
                "name": "web_search",
                "id": "srv_1",
                "input": {"query": "question"},
            },
            {
                "type": "server_tool_use",
                "name": "web_fetch",
                "id": "srv_2",
                "input": {"url": url},
            },
            {
                "type": "web_fetch_tool_result",
                "tool_use_id": "srv_2",
                "content": {"type": "web_fetch_result", "content": hidden},
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srv_1",
                "content": [
                    {
                        "type": "web_search_result",
                        "url": url,
                        "title": "Title",
                        "encrypted_content": hidden,
                    }
                ],
            },
            {
                "type": "text",
                "text": "乙丙",
                "citations": [citation, {**citation, "url": "file:///secret"}],
            },
        ]
        resp = {
            "input": [USER],
            "tools": [{"type": "web_search"}, {"type": "web_fetch_20250910"}],
            "include": ["web_search_call.action.sources", "web_search_call.results"],
        }
        reply = Adapter(RESPONSES, resp).response({"content": blocks})
        events = _stream(RESPONSES, resp, blocks)
        self.assertEqual(
            [e["sequence_number"] for e in events], list(range(len(events)))
        )
        self.assertEqual(
            sum(e["type"] == "response.web_search_call.completed" for e in events), 2
        )
        self.assertEqual(
            sum(e["type"] == "response.output_text.annotation.added" for e in events), 1
        )
        self.assertNotIn(hidden, json.dumps(events))
        self.assertNotIn("file:///secret", json.dumps(events))
        self.assertNotIn("srv_", json.dumps(reply))
        for response in (reply, events[-1]["response"]):
            first, search, fetch, last = response["output"]
            self.assertEqual(first["content"][0]["text"], "甲")
            self.assertEqual(search["status"], "completed")
            self.assertEqual(fetch["action"], {"type": "open_page", "url": url})
            self.assertEqual(search["action"]["sources"], [{"type": "url", "url": url}])
            self.assertEqual(search["results"][0]["title"], "Title")
            (ref,) = last["content"][0]["annotations"]
            self.assertEqual(
                (ref["start_index"], ref["end_index"], ref["url"]), (0, 2, url)
            )
            history = Adapter(
                RESPONSES, {**resp, "input": [USER, *response["output"], USER]}
            ).body["messages"]
            self.assertEqual(
                [m["role"] for m in history], ["user", "assistant", "user"]
            )
        opts = {"messages": [USER]}
        message = Adapter(CHAT, opts).response({"content": blocks})["choices"][0][
            "message"
        ]
        self.assertEqual(message["content"], "甲乙丙")
        (ref,) = message["annotations"]
        self.assertEqual(
            ref["url_citation"],
            {"title": "标题", "url": url, "start_index": 1, "end_index": 3},
        )
        chunks = _stream(CHAT, opts, blocks)
        refs = [
            b
            for c in chunks[:-2]
            for b in c["choices"][0]["delta"].get("annotations", [])
        ]
        self.assertEqual(refs, message["annotations"])

    def test_failed_search_is_not_a_success_and_never_emits_client_tool_calls(self):
        call = {
            "type": "server_tool_use",
            "name": "web_search",
            "id": "srv_X",
            "input": {"query": "topic"},
        }
        result = {
            "type": "web_search_tool_result",
            "tool_use_id": "srv_X",
            "content": {"type": "web_search_tool_result_error", "error_code": "test"},
        }
        for blocks, status in (([call], "incomplete"), ([call, result], "failed")):
            events = _stream(RESPONSES, {"input": "hello"}, blocks)
            self.assertNotIn(
                "response.web_search_call.completed", [e["type"] for e in events]
            )
            self.assertEqual(events[-1]["response"]["output"][0]["status"], status)
            chunks = _stream(CHAT, {"messages": [USER]}, blocks)
            self.assertNotIn("tool_calls", json.dumps(chunks))


class OpenAIIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from gateway import start_gateway

        mock = start_mock()
        cls.addClassCleanup(mock.server_close)
        cls.addClassCleanup(mock.shutdown)
        server = start_gateway(
            {KEY: "fake-a"},
            base_url=f"http://127.0.0.1:{mock.server_port}",
            port=0,
            tool_timeout=15,
        )
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        cls.url = f"http://127.0.0.1:{server.server_port}"

    def post(self, path, *, expected=200, **body):
        req = Request(
            self.url + path,
            json.dumps({"model": "sonnet", **body}).encode(),
            {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"},
        )
        try:
            with build_opener(ProxyHandler({})).open(req, timeout=35) as reply:
                self.assertEqual(reply.status, expected)
                if not body.get("stream"):
                    return json.load(reply)
                self.assertEqual(reply.headers.get_content_type(), "text/event-stream")
                data = []
                name = None
                for line in reply.read().decode().splitlines():
                    if line.startswith("event:"):
                        name = line[6:].strip()
                    if line.startswith("data:"):
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            data.append(raw)
                        else:
                            item = json.loads(raw)
                            if path == RESPONSES:
                                self.assertEqual(name, item["type"])
                            data.append(item)
                        name = None
                return data
        except HTTPError as e:
            with e:
                if e.code == expected:
                    return json.load(e)["error"]
                self.fail(f"HTTP {e.code}: {e.read()[:500]!r}")

    def test_bad_effort_is_rejected_before_launch(self):
        with patch("runtime.Terminal") as launch:
            for value in ("minimal", "unknown", "", 1, True, [], {}):
                with self.subTest(value=value):
                    error = self.post(
                        CHAT, expected=400, messages=[USER], reasoning_effort=value
                    )
                    self.assertIn("reasoning_effort", error["message"])
                    error = self.post(
                        RESPONSES, expected=400, input="hi", reasoning={"effort": value}
                    )
                    self.assertIn("reasoning.effort", error["message"])
            error = self.post(RESPONSES, expected=400, input="hi", reasoning="high")
            self.assertIn("reasoning must be an object", error["message"])
            error = self.post(
                RESPONSES,
                expected=400,
                input="hi",
                reasoning={"effort": "low"},
                reasoning_effort="high",
            )
            self.assertIn("Conflicting", error["message"])
            launch.assert_not_called()

    def test_responses_continuation_keeps_effort_and_rejects_changes(self):
        first = self.post(
            RESPONSES, input="effort-check", reasoning={"effort": "medium"}
        )
        follow = {"previous_response_id": first["id"], "input": "history?"}
        error = self.post(
            RESPONSES,
            expected=400,
            previous_response_id=first["id"],
            input=[USER, {"role": "user", "content": "second independent turn"}],
            reasoning={"effort": "medium"},
        )
        self.assertIn("one new turn", error["message"])
        self.post(RESPONSES, expected=409, **follow, reasoning={"effort": "low"})
        self.post(RESPONSES, expected=409, **follow)
        reply = self.post(RESPONSES, **follow, reasoning={"effort": "medium"})
        self.assertIn("effort-check", reply["output"][0]["content"][0]["text"])

    def test_chat_text_and_stream(self):
        first = [{"role": "user", "content": "青色 apple"}]
        reply = self.post(CHAT, messages=first)
        self.assertEqual(reply["object"], "chat.completion")
        msg = reply["choices"][0]["message"]
        self.assertEqual(msg["content"], "echo: 青色 apple")
        chunks = self.post(
            CHAT,
            messages=[*first, msg, {"role": "user", "content": "history?"}],
            stream=True,
            stream_options={"include_usage": True},
        )
        self.assertEqual(chunks[-1], "[DONE]")
        self.assertEqual(chunks[-2]["choices"], [])
        self.assertIn("total_tokens", chunks[-2]["usage"])
        self.assertEqual(chunks[-3]["choices"][0]["finish_reason"], "stop")
        text = "".join(
            chunk["choices"][0]["delta"].get("content", "") for chunk in chunks[:-2]
        )
        self.assertIn("青色 apple", text)
        self.assertIn("history?", text)

    def test_chat_tool_stream_and_reply(self):
        chunks = self.post(CHAT, messages=[USER], tools=TOOLS_CHAT, stream=True)
        self.assertEqual(chunks[-1], "[DONE]")
        self.assertEqual(chunks[-3]["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(chunks[-2]["choices"], [])
        self.assertIn("usage", chunks[-2])
        deltas = [
            call
            for chunk in chunks[:-2]
            for call in chunk["choices"][0]["delta"].get("tool_calls", [])
        ]
        self.assertEqual(deltas[0]["function"]["name"], FUNCTION["name"])
        self.assertNotIn("arguments", deltas[0]["function"])
        args = "".join(d["function"]["arguments"] for d in deltas[1:])
        self.assertEqual(json.loads(args), {"id": "42"})
        call = {
            "type": "function",
            "id": deltas[0]["id"],
            "function": {"name": FUNCTION["name"], "arguments": args},
        }
        reply = self.post(
            CHAT,
            messages=[
                USER,
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "content": "shipped", "tool_call_id": call["id"]},
            ],
            tools=TOOLS_CHAT,
        )
        self.assertEqual(reply["choices"][0]["message"]["content"], "result: shipped")

    def test_responses_tool_stream_and_reply(self):
        events = self.post(RESPONSES, input=[USER], tools=TOOLS_RESPONSES, stream=True)
        self.assertEqual(events[0]["type"], "response.created")
        self.assertEqual(events[-1]["type"], "response.completed")
        self.assertEqual(
            [e["sequence_number"] for e in events], list(range(len(events)))
        )
        (call,) = events[-1]["response"]["output"]
        self.assertEqual(call["type"], "function_call")
        self.assertEqual(call["name"], FUNCTION["name"])
        args = "".join(
            e["delta"]
            for e in events
            if e["type"] == "response.function_call_arguments.delta"
        )
        self.assertEqual(json.loads(args), {"id": "42"})
        self.assertEqual(args, call["arguments"])
        result = {
            "type": "function_call_output",
            "call_id": call["call_id"],
            "output": "arrived",
        }
        reply = self.post(RESPONSES, input=[USER, call, result], tools=TOOLS_RESPONSES)
        self.assertEqual(reply["output"][0]["content"][0]["text"], "result: arrived")
        self.assertEqual(reply["status"], "completed")

    def test_responses_text_and_stream(self):
        events = self.post(RESPONSES, input="雪 leopard", stream=True)
        text = "".join(
            e["delta"] for e in events if e["type"] == "response.output_text.delta"
        )
        self.assertEqual(text, "echo: 雪 leopard")
        self.assertEqual(
            events[-1]["response"]["output"][0]["content"][0]["text"], text
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
