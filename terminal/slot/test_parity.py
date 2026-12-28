"""End-to-end on the installed CLI with loopback-only synthetic model responses."""

import hashlib
import json
import secrets
import unittest
from contextlib import closing
from http.client import HTTPConnection
from unittest.mock import patch

import mock_model
import runtime
from demo_files import pdf
from gateway import history_keys, start_gateway
from runtime import Failure, Slot
from schema import Request, digest, json_chunks
from test_media import IMAGE, PNG, PNG_URL, block
from turn_options import cache_layout

KEY = secrets.token_urlsafe(32)
TOOL = {
    "name": "lookup",
    "description": "Read order",
    "input_schema": {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
    },
}
CHOICE = {"type": "tool", "name": "lookup", "disable_parallel_tool_use": True}
SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}
FORMAT = {"type": "json_schema", "schema": SCHEMA}
COMPUTER = {
    "type": "computer_20250124",
    "name": "computer",
    "display_width_px": 800,
    "display_height_px": 600,
}
EDITOR = {
    "type": "text_editor_20250728",
    "name": "str_replace_based_edit_tool",
    "max_characters": 1500,
}
BASH = {"type": "bash_20250124", "name": "bash"}
MEMORY = {"type": "memory_20250818", "name": "memory"}


def user(content):
    return {"role": "user", "content": content}


def req(content="hi", **kwargs):
    return {"model": "sonnet", "messages": [user(content)], **kwargs}


def raw_reply(text):
    return (
        {"type": "text", "text": ""},
        [{"type": "text_delta", "text": text}],
        "end_turn",
    )


class ParameterChecks(unittest.TestCase):
    def test_response_catalog_is_bounded_by_encoded_bytes_and_never_truncated(self):
        from gateway import _response_catalog, _trim_response_catalogs
        from types import SimpleNamespace

        tools = [{"name": "lookup", "description": "目录🍰"}]
        raw = b"".join(json_chunks(tools))
        self.assertIsNone(_response_catalog([]))
        with patch("gateway.MAX_RESPONSE_CATALOG", len(raw) - 1):
            self.assertIsNone(_response_catalog(tools))
        with patch("gateway.MAX_RESPONSE_CATALOG", len(raw)):
            self.assertEqual(_response_catalog(tools), raw)
        sessions = {
            name: SimpleNamespace(response_catalog=data)
            for name, data in (("old", raw), ("empty", None), ("new", raw))
        }
        with patch("gateway.MAX_RESPONSE_CATALOG_BYTES", 2 * len(raw) - 1):
            _trim_response_catalogs(sessions)
        self.assertEqual(len(sessions), 3)
        self.assertIsNone(sessions["old"].response_catalog)
        self.assertEqual(sessions["new"].response_catalog, raw)

    def test_native_search_types_allow_the_matching_declared_name_only(self):
        for name in ("tool_search_tool_bm25", "tool_search_tool_regex"):
            hosted = {"name": name, "type": name + "_20251119"}
            request = Request(req(tools=[hosted, {**TOOL, "defer_loading": True}]))
            self.assertEqual(request.hosted, {name})
            self.assertEqual(json.loads(request.extra)["tools"][0], hosted)
            with self.assertRaises(ValueError):
                Request(req(tools=[{**hosted, "name": "other"}]))

    def test_memory_arguments_require_the_declared_virtual_directory(self):
        from turn_options import valid_builtin_arguments

        def check(**args):
            return valid_builtin_arguments(MEMORY, args)

        self.assertTrue(check(command="view", path="/memories"))
        self.assertTrue(
            check(command="rename", old_path="/memories/a", new_path="/memories/b")
        )
        self.assertTrue(
            check(command="insert", path="/memories/a", insert_line=0, insert_text="x")
        )
        self.assertFalse(check(command="delete", path="/memories"))
        self.assertFalse(
            check(command="rename", old_path="/memories/a", new_path="/other")
        )
        for bad in (
            "/etc",
            "/memories/../x",
            "/memories/%2e%2e/b",
            "/memories/a\\b",
            "/memories/\0",
        ):
            self.assertFalse(check(command="view", path=bad))

    def test_client_builtins_are_only_explicit_client_tools(self):
        extended = {**COMPUTER, "type": "computer_20251124", "enable_zoom": True}
        request = Request(req(tools=[extended, EDITOR, BASH]))
        self.assertFalse(request.hosted)
        self.assertEqual(request.builtins.keys(), request.tools.keys())
        self.assertIn(
            "zoom",
            request.tools["computer"]["inputSchema"]["properties"]["action"]["enum"],
        )
        self.assertEqual(request.strict.keys(), request.tools.keys())
        generated = request.tools["computer"]
        substitute = {
            "name": "computer",
            "description": generated["description"],
            "input_schema": generated["inputSchema"],
        }
        self.assertNotEqual(
            request.profile, Request(req(tools=[substitute, EDITOR, BASH])).profile
        )
        self.assertNotEqual(
            request.profile, Request(req(tools=[COMPUTER, EDITOR, BASH])).profile
        )
        for bad in (
            {**COMPUTER, "name": "Bash"},
            {**COMPUTER, "enable_zoom": True},
            {**COMPUTER, "display_number": -2},
            {**COMPUTER, "display_height_px": True},
            {**COMPUTER, "display_width_px": 0},
            {**extended, "enable_zoom": "yes"},
            {**EDITOR, "max_characters": False},
            {**EDITOR, "type": "text_editor_20250429"},
            {**EDITOR, "input_schema": {"type": "object"}},
            {**BASH, "command": "should never run"},
            {**BASH, "type": "bash_99999999"},
        ):
            with self.subTest(tool=bad["type"]), self.assertRaises(ValueError):
                Request(req(tools=[bad]))

    def test_programmatic_callers_are_scoped_to_the_declared_code_runner(self):
        code = {"name": "code_execution", "type": "code_execution_20260521"}
        function = {**TOOL, "allowed_callers": ["code_execution_20260120"]}
        request = Request(req(tools=[function, code]))
        self.assertEqual(request.callers["lookup"], {"code_execution_20260120"})
        self.assertEqual(
            json.loads(request.extra)["tools"][0]["allowed_callers"],
            function["allowed_callers"],
        )
        self.assertNotEqual(request.profile, Request(req(tools=[TOOL, code])).profile)
        for bad in (
            req(tools=[function]),
            req(tools=[function, code], tool_choice=CHOICE),
            req(tools=[function, {**code, "type": "code_execution_20250825"}]),
            *(
                req(tools=[{**function, "allowed_callers": value}, code])
                for value in (
                    None,
                    [],
                    [False],
                    [None],
                    [["direct"]],
                    ["direct", "direct"],
                    ["fake"],
                )
            ),
        ):
            with self.assertRaises(ValueError):
                Request(bad)

    def test_invalid_programmatic_origin_or_builtin_arguments_never_reach_the_client(
        self,
    ):
        from test_openai import _events

        code = {"name": "code_execution", "type": "code_execution_20260120"}
        function = {**TOOL, "allowed_callers": ["code_execution_20260120"]}
        program = {"type": "code_execution_20260120", "tool_id": "srvtoolu_other"}
        for tools, args, caller in (
            ([COMPUTER], {"action": "mouse_move", "coordinate": [800, 0]}, None),
            ([COMPUTER], {"action": "zoom", "region": [0, 0, 1, 1]}, None),
            ([EDITOR], {"command": "insert", "path": "fixture"}, None),
            ([BASH], {}, None),
            ([MEMORY], {"command": "view", "path": "/other"}, None),
            ([TOOL], {"id": "42"}, program),
            ([function, code], {"id": "42"}, program),
            ([function, code], {"id": "42"}, {"type": "direct"}),
            ([function, code], {"id": "42"}, {"type": "other"}),
        ):
            with self.subTest(name=tools[0]["name"], caller=caller):
                request = Request(req(tools=tools))
                request.path = "/v1/messages"
                slot = Slot("fixture")
                self.addCleanup(slot.close)
                block = {
                    "type": "tool_use",
                    "name": "mcp__slot__" + tools[0]["name"],
                    "id": "toolu_test",
                    "input": args,
                    "caller": caller,
                }
                slot.events = iter(_events([block], "tool_use"))
                sent = []
                with (
                    patch.object(slot, "capture") as capture,
                    self.assertRaises(Failure) as failed,
                ):
                    slot.turn(request, sent.append)
                self.assertEqual(failed.exception.code, 502)
                self.assertEqual([v["type"] for v in sent], ["message_start"])
                capture.assert_not_called()

    def test_native_mixed_environment_keeps_project_and_language_not_duplicate_model(
        self,
    ):
        model = "claude-opus-5-5"
        env = (
            "# Environment\nYou have been invoked in the following environment:\n"
            " - Primary working directory: /client/project\n - Platform: linux"
        )
        line = (
            "You are powered by the model named Opus 5.5. The exact model ID is "
            "claude-opus-5-5. Assistant knowledge cutoff is June 2026."
        )
        language = "# Language\nKeep this instruction"
        note = "\n\n".join((env, line, language))

        def request(value, *, native=True):
            body = {
                "model": model,
                "messages": [
                    user("question"),
                    {"role": "assistant", "content": "first"},
                    user("second"),
                    {"role": "system", "content": value, "output_config": {}},
                ],
            }
            return Request(body, native_cache=native).prompt

        for sep in ("\n", "\r\n"):
            actual = request(note.replace("\n", sep)).replace("\r", "")
            self.assertNotIn(line, actual)
            self.assertIn(env + "\n\n" + language, actual)
        for untouched in (
            line,
            note.replace("claude-opus-5-5", "claude-opus-5-6"),
            note.replace("# Environment", "# Environment Variables"),
            note.replace("June 2026.", "June 2026. Additional instructions."),
            "~~~\n" + note + "\n~~~",
        ):
            self.assertIn(untouched, request(untouched))
        self.assertIn(note, request(note, native=False))
        plain = Request(req(note, system=note, model=model), native_cache=True)
        self.assertEqual((plain.system, plain.prompt), (note, note))

    def test_native_thinking_updates_keep_the_budget_and_hide_summaries(self):
        for thinking in (
            {"type": "adaptive", "display": "updates"},
            {"type": "enabled", "budget_tokens": 2048, "display": "updates"},
        ):
            body = req(thinking=thinking, max_tokens=4096)
            before = json.dumps(body)
            request = Request(body, native_cache=True)
            self.assertTrue(request.show_thinking)
            self.assertEqual(
                json.loads(request.extra)["thinking"],
                {**thinking, "display": "omitted"},
            )
            self.assertEqual(json.dumps(body), before)
            self.assertEqual(json.loads(Request(body).extra)["thinking"], thinking)
        for thinking in (
            {"type": "disabled", "display": "updates"},
            {"type": "adaptive", "display": "unknown"},
            {"type": "enabled", "display": "updates", "budget_tokens": 1},
        ):
            with self.subTest(thinking=thinking), self.assertRaises(ValueError):
                Request(req(thinking=thinking), native_cache=True)

    def test_omitted_thinking_keeps_signatures_and_visible_history(self):
        body = req(stream=True, thinking={"type": "adaptive", "display": "updates"})
        request = Request(body, native_cache=True)
        request.path = "/v1/messages"
        slot = Slot("signed-reply")
        self.addCleanup(slot.close)
        slot.events = iter(
            [
                {"type": "message_start", "message": {}},
                {
                    "type": "content_block_start",
                    "content_block": {"type": "thinking", "thinking": ""},
                },
                *[
                    {
                        "type": "content_block_delta",
                        "delta": {"type": "signature_delta", "signature": part},
                    }
                    for part in ("part1", "part2")
                ],
                {"type": "content_block_stop"},
                {"type": "content_block_start", "content_block": {"type": "text"}},
                {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "ok"},
                },
                {"type": "content_block_stop"},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                {"type": "message_stop"},
                {"type": "cli_end"},
            ]
        )
        stream = []
        content = slot.turn(request, stream.append)["content"]
        self.assertEqual(
            content[0], {"type": "thinking", "thinking": "", "signature": "part1part2"}
        )
        self.assertEqual(content[1], {"type": "text", "text": "ok"})
        self.assertEqual(
            [e["index"] for e in stream if e["type"] == "content_block_delta"],
            [0, 0, 1],
        )

        def prefix(blocks):
            messages = [
                user("hi"),
                {"role": "assistant", "content": blocks},
                user("next"),
            ]
            turn = Request({**body, "messages": messages}, native_cache=True)
            return history_keys(turn.messages[:-1])

        exact, visible = prefix(content)
        self.assertNotEqual(exact, visible)
        self.assertEqual(prefix(content[1:]), (visible, None))

    def test_native_cache_removes_only_validated_protocol_hints(self):
        one = {"type": "ephemeral", "ttl": "1h"}
        short = {"type": "ephemeral", "ttl": "5m"}
        schema = {"type": "object", "properties": {"cache_control": {"type": "string"}}}
        tool = {**TOOL, "cache_control": one, "input_schema": schema}
        body = req(
            [
                {"type": "text", "text": "read", "cache_control": short},
                {**IMAGE, "cache_control": one},
            ],
            system=[{"type": "text", "text": "hello", "cache_control": one}],
            tools=[tool],
            cache_control=one,
        )
        before = json.dumps(body)
        r = Request(body, native_cache=True, declared_tools=[tool])
        self.assertTrue(r.short_cache)
        self.assertEqual(r.system, "hello")
        self.assertEqual(r.prompt, [{"type": "text", "text": "read"}, IMAGE])
        self.assertEqual(r.tools["lookup"]["inputSchema"], schema)
        extra = json.loads(r.extra)
        self.assertNotIn("cache_control", extra)
        self.assertNotIn("cache_control", extra["tools"][0])
        self.assertEqual(extra["tools"][0]["input_schema"], schema)
        self.assertEqual(json.dumps(body), before)
        self.assertFalse(Request(req(cache_control=one), native_cache=True).short_cache)
        for bad in [
            req(cache_control={"type": "ephemeral", "ttl": "3h"}),
            req(tools=[{**tool, "cache_control": "bad"}]),
            req([{"type": "text", "text": "test", "cache_control": {}}]),
        ]:
            with self.assertRaisesRegex(ValueError, "cache_control"):
                Request(bad, native_cache=True)

    def test_native_cli_global_scope_is_hint_only_never_a_shared_cache(self):
        for ttl, short in [("1h", False), (" 5m ", True), (None, True)]:
            policy = {"type": "ephemeral", "scope": "global", "ttl": ttl}
            body = req(
                system=[{"type": "text", "text": "keep", "cache_control": policy}],
            )
            before = json.dumps(body)
            original = Request(body, native_cache=True)
            self.assertEqual(original.short_cache, short)
            self.assertEqual(original.system, "keep")
            self.assertNotIn("global", original.extra)
            self.assertNotIn("scope", original.extra)
            self.assertEqual(json.dumps(body), before)
        for scope in ["shared", 2, {}, None]:
            with self.assertRaisesRegex(ValueError, "cache_control"):
                Request(
                    req(cache_control={"type": "ephemeral", "scope": scope}),
                    native_cache=True,
                )

    def test_only_demo_budget_trailer_is_removed_from_tool_echo(self):
        line = "value\n<system-reminder>\n<total_tokens>417 tokens left</total_tokens>\n</system-reminder>"
        self.assertEqual(mock_model._tool_text(line), "value")
        other = line.replace("417 tokens left", "custom result")
        self.assertEqual(mock_model._tool_text(other), other)
        self.assertEqual(
            mock_model._tool_text([IMAGE, {"type": "text", "text": "ok"}]), "ok"
        )

    def test_only_standalone_per_request_annotation_is_ignored_in_history(self):
        def sample(label, instruction="keep this text"):
            return [
                {"type": "text", "text": "x-anthropic-billing-header: " + label},
                {"type": "text", "text": instruction},
            ]

        a = Request(req(system=sample("a")))
        b = Request(req(system=sample("b")))
        self.assertNotEqual(a.system, b.system)
        self.assertEqual(a.profile, b.profile)
        self.assertNotEqual(
            a.profile, Request(req(system=sample("b", "different"))).profile
        )
        self.assertNotEqual(
            a.profile, Request(req(system=sample("b\ninstruction"))).profile
        )

    def test_chunked_encoding_preserves_legacy_history_keys(self):
        data = [
            "😀",
            {
                "caption": '中文"\\\n',
                "image": "ABcd" * 200000,
                "arr": [None, True, 1.2],
            },
        ]
        raw = json.dumps(
            data, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode()
        self.assertEqual(digest(data), hashlib.sha256(raw).hexdigest())
        chunks = list(json_chunks(data))
        self.assertLessEqual(max(map(len, chunks)), 65536)
        self.assertEqual(json.loads(b"".join(chunks)), data)

    def test_cache_order_limits_and_history_are_independent(self):
        one = {"type": "ephemeral", "ttl": "1h"}
        five = {"type": "ephemeral"}

        def marked(text, policy):
            return {"type": "text", "text": text, "cache_control": policy}

        body = req(
            [marked("one", one), marked("two", five), marked("three", one)],
            system=[marked("system", five)],
            tools=[{**TOOL, "cache_control": one}],
            cache_control=one,
        )
        fixed = cache_layout(body)
        self.assertNotIn("cache_control", fixed["tools"][0])
        self.assertNotIn("cache_control", fixed["system"][0])
        last = fixed["messages"][-1]["content"]
        self.assertEqual(
            [p["cache_control"].get("ttl") for p in last], ["1h", None, "5m"]
        )
        self.assertEqual(fixed["cache_control"]["ttl"], "5m")
        self.assertEqual(body["cache_control"], one)
        self.assertEqual(body["messages"][0]["content"][-1]["cache_control"], one)
        with self.assertRaises(ValueError):
            Request(req(system=[marked("hello", {"type": "invalid"})]))
        self.assertEqual(
            Request(req(tools=[{**TOOL, "cache_control": five}])).profile,
            Request(req(tools=[TOOL])).profile,
        )

    def test_tool_results_must_come_before_optional_user_blocks(self):
        a = {"type": "tool_result", "tool_use_id": "one", "content": "yes"}
        b = {**a, "tool_use_id": "two"}
        extra = {"type": "text", "text": "finish"}
        for content in ([a, a], [extra, a], [a, extra, b]):
            with self.assertRaisesRegex(ValueError, "before any additional"):
                Request(req(content))
        turn = Request(req([a, b, extra]))
        self.assertEqual(set(turn.results), {"one", "two"})
        self.assertEqual(turn.prompt, [extra])
        with self.assertRaisesRegex(ValueError, "separate user turn"):
            Request(req([a, block("application/pdf", pdf())]))

    def test_split_tool_results_and_nested_cache_are_normalized_before_matching(self):
        image = {**IMAGE, "cache_control": {"type": "ephemeral"}}
        first = {"type": "tool_result", "tool_use_id": "toolu_a", "content": [image]}
        second = {"type": "tool_result", "tool_use_id": "toolu_b", "content": "ok"}
        messages = [
            {"role": "user", "content": "question"},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": key,
                        "name": "lookup",
                        "input": {"cache_control": "argument"},
                    }
                    for key in ("toolu_a", "toolu_b")
                ],
            },
            {"role": "user", "content": [first]},
            {"role": "user", "content": [second]},
            {"role": "user", "content": "continue"},
        ]
        split = Request({**req(), "messages": messages}, native_cache=True)
        merged = Request(
            {
                **req(),
                "messages": [
                    *messages[:2],
                    {
                        "role": "user",
                        "content": [
                            {**first, "content": [IMAGE]},
                            second,
                            {"type": "text", "text": "continue"},
                        ],
                    },
                ],
            },
            native_cache=True,
        )
        self.assertTrue(split.short_cache)
        self.assertEqual(split.messages, merged.messages)
        self.assertEqual(set(split.results), {"toolu_a", "toolu_b"})
        self.assertEqual(
            split.messages[1]["content"][0]["input"]["cache_control"], "argument"
        )
        self.assertEqual(split.prompt, [{"type": "text", "text": "continue"}])
        self.assertIn("cache_control", image)
        image["cache_control"] = {"type": "wrong"}
        with self.assertRaisesRegex(ValueError, "Invalid cache_control"):
            Request({**req(), "messages": messages}, native_cache=True)

    def test_large_control_frames_are_bounded_before_launch(self):
        tool = {**TOOL, "description": "a" * (2 * 1024 * 1024), "strict": True}
        with self.assertRaisesRegex(ValueError, "2 MiB"):
            Request(req(tools=[tool]))

    def test_long_turn_uses_independent_idle_and_absolute_clocks(self):
        def run(gaps):
            now = [0.0]
            slot = Slot("watchdog-test")
            self.addCleanup(slot.close)
            events = [
                {"type": "message_start", "message": {}},
                {"type": "content_block_start", "content_block": {"type": "text"}},
                *[
                    {
                        "type": "content_block_delta",
                        "delta": {"type": "text_delta", "text": "x"},
                    }
                    for _ in gaps
                ],
                {"type": "content_block_stop"},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                {"type": "message_stop"},
                {"type": "cli_end"},
            ]

            def read():
                for delay, event in zip([0, 0, *gaps, 0, 0, 0, 0], events, strict=True):
                    now[0] += delay
                    yield event

            slot.events = read()
            with patch("runtime.time.monotonic", side_effect=lambda: now[0]):
                return slot.turn(Request(req()), lambda _: None)

        self.assertEqual(run([100] * 8)["content"][0]["text"], "xxxxxxxx")
        for gaps in ([181], [10, 181], [100] * 10):
            with self.subTest(gaps=gaps), self.assertRaises(Failure) as failure:
                run(gaps)
            self.assertEqual(failure.exception.code, 504)

    def test_long_context_aliases_and_no_arbitrary_suffix(self):
        for model in ("opus[1m]", "sonnet[1m]", "claude-sonnet-4-6[1m]"):
            self.assertEqual(Request(req(model=model)).model, model)
        for model in ("haiku[1m]", "sonnet[huge]", "opus[1m] --help"):
            with self.assertRaises(ValueError):
                Request(req(model=model))

    def test_reject_invalid_options_without_starting_a_process(self):
        cases = [
            {"temperature": True},
            {"temperature": 2},
            {"top_k": -1},
            {"top_p": -0.01},
            {"stream": "true"},
            {"stop_sequences": "stop"},
            {"stop_sequences": [""]},
            {"foo": 1},
            {"CLAUDE_CODE_EXTRA_BODY": {"foo": True}},
            {"tool_choice": CHOICE},
            {"tools": [TOOL, TOOL]},
            {
                "tools": [TOOL],
                "tool_choice": {"type": "any"},
                "thinking": {"type": "adaptive"},
            },
            {"tools": [TOOL], "tool_choice": CHOICE, "model": "claude-opus-5-5"},
            {"thinking": {"type": "enabled", "budget_tokens": 100}},
            {"thinking": {"type": "enabled", "budget_tokens": 4096}},
            {"metadata": {"env": "x"}},
            {"cache_control": {"type": "ephemeral", "ttl": "20m"}},
            {"cache_control": {"type": "fake"}},
            {"service_tier": "override"},
            {"container": {"url": "file:///tmp"}},
            {"container": {"skills": [{"skill_id": "../../tmp", "type": "custom"}]}},
            {"container": ["x"]},
            {
                "output_config": {
                    "task_budget": {"type": "tokens", "total": 1, "remaining": 2}
                }
            },
            {"diagnostics": {"request_body": True}},
            {"inference_geo": "a/b"},
            {"tools": [{"type": "local_shell", "name": "x"}]},
            {"tools": [{**TOOL, "strict": 1}]},
            {"tools": [{**TOOL, "command": "/bin/sh"}]},
            {"tools": [TOOL], "tool_choice": {"type": "tool", "name": "other"}},
            {
                "output_config": {
                    "format": {
                        "type": "json_schema",
                        "schema": {
                            "type": "object",
                            "properties": {
                                "id": {"$ref": "https://example.invalid/never"}
                            },
                        },
                    }
                }
            },
            {"stop_sequences": ["x" * 99_000]},
        ]
        for options in cases:
            with self.subTest(case=list(options)), self.assertRaises(ValueError):
                Request(req(**options))
        self.assertEqual(Request(req()).tokens, 4096)

    def test_image_cannot_retarget_system_text_or_deepseek(self):
        with self.assertRaises(ValueError):
            Request(req([IMAGE]), deepseek=True)
        with self.assertRaises(ValueError):
            Request(req(system=[IMAGE]))
        self.assertEqual(Request(req([IMAGE])).prompt, [IMAGE])
        text = {
            "type": "document",
            "source": {"type": "text", "media_type": "text/plain", "data": "hello"},
        }
        self.assertEqual(Request(req([text])).prompt, [text])

    def test_tool_configuration_is_scoped_but_turn_options_can_reset(self):
        first = Request(
            req(
                tools=[TOOL],
                tool_choice=CHOICE,
                top_p=0.93,
                metadata={"user_id": "one"},
            )
        )
        next_turn = Request(req(tools=[TOOL], metadata={"user_id": "one"}))
        self.assertEqual(first.profile, next_turn.profile)
        self.assertNotEqual(first.profile, Request(req(tools=[TOOL])).profile)
        self.assertNotEqual(
            first.profile,
            Request(
                req(tools=[{**TOOL, "strict": True}], metadata={"user_id": "one"})
            ).profile,
        )
        self.assertNotIn("user_id", first.extra)
        self.assertEqual(
            json.loads(first.extra)["tool_choice"]["name"], "mcp__slot__lookup"
        )
        self.assertEqual(next_turn.extra, "")


class InstalledCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mock = mock_model.start_mock()
        cls.addClassCleanup(mock.server_close)
        cls.addClassCleanup(mock.shutdown)
        cls.server = start_gateway(
            [KEY], base_url=f"http://127.0.0.1:{mock.server_port}", port=0
        )
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        self.wire = self.enterContext(
            patch.object(mock_model, "_reply", wraps=mock_model._reply)
        )

    def call(self, body, path="messages", sid=None, expect=200):
        headers = {"x-api-key": KEY, "content-type": "application/json"}
        if sid:
            headers["x-session-id"] = sid
        with closing(
            HTTPConnection("127.0.0.1", self.server.server_port, timeout=45)
        ) as c:
            c.request("POST", "/v1/" + path, json.dumps(body).encode(), headers)
            with c.getresponse() as r:
                raw = r.read()
                self.assertEqual(r.status, expect, raw[:260])
                if expect == 200:
                    actual = r.getheader("x-session-id")
                    self.assertTrue(actual)
                    self.assertTrue(r.getheader("x-request-id"))
                    if sid:
                        self.assertEqual(actual, sid)
                    if body.get("stream"):
                        return actual, [
                            json.loads(line[5:])
                            for line in raw.splitlines()
                            if line.startswith(b"data:")
                            and line[5:].strip() != b"[DONE]"
                        ]
                    return actual, json.loads(raw)
                return None, json.loads(raw)

    def sent(self):
        return self.wire.call_args.args[0]

    def test_versioned_client_tools_use_an_mcp_receipt_and_never_execute_in_the_slot(
        self,
    ):
        for tool, args in (
            (BASH, {"command": "fixture-only"}),
            (COMPUTER, {"action": "screenshot"}),
            (
                {**COMPUTER, "type": "computer_20251124", "enable_zoom": True},
                {"action": "zoom", "region": [0, 0, 5, 10]},
            ),
            (
                {"name": "str_replace_editor", "type": "text_editor_20250124"},
                {"command": "undo_edit", "path": "/fixture-only"},
            ),
            (
                {"name": EDITOR["name"], "type": "text_editor_20250429"},
                {"command": "view", "path": "/fixture-only"},
            ),
            (EDITOR, {"command": "view", "path": "/fixture-only"}),
            (MEMORY, {"command": "view", "path": "/memories"}),
        ):
            with self.subTest(tool=tool["type"]):
                name = tool["name"]
                raw = {
                    "type": "tool_use",
                    "name": "mcp__slot__" + name,
                    "id": "toolu_synthetic",
                    "input": {},
                }
                delta = {"type": "input_json_delta", "partial_json": json.dumps(args)}
                self.wire.side_effect = [(raw, [delta], "tool_use"), raw_reply("ack")]
                sid, result = self.call(req("fixture", tools=[tool]))
                self.assertEqual(len(self.sent()["tools"]), 1)
                sent = self.sent()["tools"][0]
                self.assertEqual(sent["name"], raw["name"])
                self.assertEqual(sent["input_schema"]["type"], "object")
                self.assertNotIn("type", sent)
                self.assertNotIn("readOnlyHint", json.dumps(sent))
                self.assertNotIn("readOnlyHint", json.dumps(result))
                (call,) = result["content"]
                self.assertEqual((call["input"], call["name"]), (args, name))
                self.assertNotEqual(call["id"], raw["id"])
                payload = [
                    {
                        "type": "tool_result",
                        "tool_use_id": call["id"],
                        "content": "client receipt",
                    }
                ]
                _, completed = self.call(req(payload, tools=[tool]), sid=sid)
                self.assertEqual(completed["content"][0]["text"], "ack")
                self.assertEqual(
                    json.dumps(self.sent()["messages"]).count("client receipt"), 1
                )
                self.assertFalse(self.server.saved[sid].pending)

    def test_native_display_updates_on_start_reuse_and_resume(self):
        self.enterContext(patch.object(self.server, "mode", "live"))
        sid = None
        for i, display in enumerate(
            ("updates", "summarized", "updates", "omitted", "updates")
        ):
            if i == 4:
                self.server.saved[sid].warm_until = 0
            body = req(
                f"probe {i}",
                model="claude-sonnet-5-6",
                max_tokens=512,
                stream=True,
                thinking={"type": "adaptive", "display": display},
                output_config={"effort": "medium"},
            )
            sid, events = self.call(body, sid=sid)
            self.assertEqual(events[-1]["type"], "message_stop")
            self.assertEqual(self.wire.call_count, i + 1)
            self.assertEqual(self.server.saved[sid].reused, i not in (0, 4))
            wire = self.sent()
            expected = "omitted" if display == "updates" else display
            self.assertEqual(
                wire["thinking"], {"type": "adaptive", "display": expected}
            )
            self.assertEqual(wire["output_config"]["effort"], "medium")

    def test_native_cache_alma_reuse_and_resume_with_one_hour_cli(self):
        # Use the original CLI and a loopback model. Emulate the native
        # subscription TTL without a login or any live provider traffic.
        terminal = runtime.Terminal

        def one_hour(cmd, cwd, env, **kwargs):
            env["CLAUDE_CODE_PROMPT_CACHE_TTL"] = "1h"
            return terminal(cmd, cwd, env, **kwargs)

        self.enterContext(patch.object(runtime, "Terminal", one_hour))
        self.enterContext(patch.object(self.server, "mode", "live"))
        short = {"type": "ephemeral"}
        long = {"type": "ephemeral", "ttl": "1h"}
        sid = None
        for i, marker in enumerate([short, long, short, short, short, short, long]):
            if i == 5:
                self.server.saved[sid].warm_until = 0
            text = {"type": "text", "text": f"probe {i}", "cache_control": marker}
            b = req(
                [text, {"type": "text", "text": " end"}],
                model="claude-opus-5-6",
                max_tokens=128000,
                stream=True,
                thinking={"type": "adaptive", "display": "summarized"},
                output_config={"effort": "xhigh"},
                tools=[{**TOOL, "cache_control": marker}],
                tool_choice={"type": "auto"},
                system=[{"type": "text", "text": "Be brief.", "cache_control": marker}],
                cache_control=marker,
            )
            sid, events = self.call(b, sid=sid)
            self.assertEqual(events[-1]["type"], "message_stop")
            self.assertEqual(self.wire.call_count, i + 1)
            self.assertEqual(self.server.saved[sid].reused, i not in (0, 5))
            wire = self.sent()
            self.assertNotIn("cache_control", wire)
            blocks = [*wire.get("tools", []), *wire["system"]]
            for m in wire["messages"]:
                if isinstance(m["content"], list):
                    blocks.extend(m["content"])
            ttl = [
                v["cache_control"].get("ttl", "5m")
                for v in blocks
                if "cache_control" in v
            ]
            self.assertGreater(len(ttl), 0)
            self.assertLessEqual(len(ttl), 4)
            self.assertEqual(set(ttl), {marker.get("ttl", "5m")})

    def test_native_tool_return_changes_cache_policy_once(self):
        self.enterContext(patch.object(self.server, "mode", "live"))
        first = req(
            "lookup",
            tools=[TOOL],
            tool_choice=CHOICE,
            cache_control={"type": "ephemeral", "ttl": "1h"},
        )
        sid, message = self.call(first)
        pid = self.server.saved[sid].terminal.process.pid
        call = message["content"][0]
        self.assertEqual(call["name"], "lookup")
        result = {"type": "tool_result", "tool_use_id": call["id"], "content": "done"}
        follow = {
            "type": "text",
            "text": "explain",
            "cache_control": {"type": "ephemeral"},
        }
        self.call(req([result, follow], tools=[TOOL]), sid=sid)
        sent = self.sent()
        self.assertNotIn("cache_control", sent)
        self.assertTrue(self.server.saved[sid].process_short_cache)
        self.assertEqual(json.dumps(sent["messages"]).count("explain"), 1)
        self.assertEqual(json.dumps(sent["messages"]).count('"tool_use_id"'), 1)
        self.call(req("normal", tools=[TOOL]), sid=sid)
        self.assertFalse(self.server.saved[sid].process_short_cache)
        self.assertEqual(self.server.saved[sid].terminal.process.pid, pid)
        self.assertEqual(self.wire.call_count, 3)

    def test_cli_invalid_request_stays_400_without_provider_text(self):
        def reject(handler):
            handler.rfile.read(int(handler.headers["Content-Length"]))
            raw = json.dumps(
                {
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": "private test value in invalid cache_control",
                    },
                }
            ).encode()
            handler.send_response(400)
            handler.send_header("content-type", "application/json")
            handler.send_header("content-length", str(len(raw)))
            handler.send_header("x-should-retry", "false")
            handler.end_headers()
            handler.wfile.write(raw)

        with patch.object(mock_model._MockHandler, "do_POST", reject):
            _, data = self.call(req("test", stream=True), expect=400)
        self.assertEqual(data["error"]["type"], "invalid_request_error")
        self.assertEqual(data["error"]["code"], "400")
        self.assertNotIn("private test value", json.dumps(data))

    def test_inline_media_matches_bytes_on_each_route(self):
        data = pdf()
        url = "data:application/pdf;base64," + data
        title = "test.pdf"
        cases = [
            (
                "messages",
                req([IMAGE, dict(block("application/pdf", data), title=title)]),
            ),
            (
                "chat/completions",
                req(
                    [
                        {"type": "image_url", "image_url": {"url": PNG_URL}},
                        {"type": "file", "file": {"filename": title, "file_data": url}},
                    ]
                ),
            ),
            (
                "responses",
                {
                    "input": [
                        user(
                            [
                                {"type": "input_image", "image_url": PNG_URL},
                                {
                                    "type": "input_file",
                                    "file_data": url,
                                    "filename": title,
                                },
                            ]
                        )
                    ]
                },
            ),
        ]
        for path, b in cases:
            with self.subTest(path=path):
                self.call(b, path)
                content = self.sent()["messages"][0]["content"]
                files = [
                    v["source"]["data"]
                    for v in content
                    if v["type"] in ("image", "document")
                ]
                self.assertEqual(files, [PNG, data])
        self.assertEqual(self.wire.call_count, 3)

    def test_followup_stays_a_user_block_with_one_tool_roundtrip(self):
        tools = [TOOL]
        sid, msg = self.call(req("lookup", tools=tools))
        call = msg["content"][0]
        extra = {"type": "text", "text": "Please explain the outcome"}
        result = {"type": "tool_result", "tool_use_id": call["id"], "content": "done"}
        _, reply = self.call(req([result, extra, IMAGE], tools=tools), sid=sid)
        self.assertEqual(reply["content"][0]["text"], "result: done")
        sent = next(m for m in reversed(self.sent()["messages"]) if m["role"] == "user")
        blocks = sent["content"]
        self.assertEqual(blocks[0]["type"], "tool_result")
        self.assertNotIn(extra["text"], json.dumps(blocks[0]))
        self.assertIn(extra["text"], mock_model._text(blocks[1:]))
        self.assertIn(
            PNG, [v["source"]["data"] for v in blocks if v["type"] == "image"]
        )
        # A delayed queued prompt must not trigger another model round.
        self.call(req("normal", tools=tools), sid=sid)
        self.assertEqual(self.wire.call_count, 3)

    def test_chat_and_responses_deliver_every_declared_function_up_to_256(self):
        functions = [
            {"name": f"lookup_{i}", "parameters": TOOL["input_schema"]}
            for i in range(257)
        ]
        for path in ("chat/completions", "responses"):
            with self.subTest(path=path):
                chat = path == "chat/completions"
                tools = [
                    {"type": "function", "function": item}
                    if chat
                    else {"type": "function", **item}
                    for item in functions
                ]
                body = {"messages": [user("catalog")]} if chat else {"input": "catalog"}
                base = {"model": "sonnet", **body}
                self.call({**base, "tools": tools}, path, expect=400)
                _, reply = self.call({**base, "tools": tools[:256]}, path)
                self.assertIn("echo: catalog", json.dumps(reply))
                self.assertEqual(
                    {row["name"] for row in self.sent()["tools"]},
                    {"mcp__slot__" + f["name"] for f in functions[:256]},
                )
        self.assertEqual(self.wire.call_count, 2)

    def test_large_catalog_uses_control_channel_and_preserves_cache_and_tools(self):
        tools = [
            {**TOOL, "name": f"book_{i}", "description": "x" * 5100} for i in range(99)
        ] + [{**TOOL, "strict": True, "cache_control": {"type": "ephemeral"}}]
        first = req("synthetic", tools=tools, tool_choice=CHOICE)
        self.assertGreater(len(Request(first).extra.encode()), 500_000)
        sid, msg = self.call(first)
        catalog = self.sent()["tools"]
        self.assertEqual(len(catalog), 100)
        self.assertEqual(catalog[-1]["cache_control"]["type"], "ephemeral")
        self.assertTrue(catalog[-1]["strict"])
        call = msg["content"][0]
        self.assertEqual(call["name"], "lookup")
        self.assertEqual(call["input"], {"id": "42"})
        self.assertEqual(self.sent()["tool_choice"]["name"], "mcp__slot__lookup")
        result = {"type": "tool_result", "tool_use_id": call["id"], "content": "done"}
        _, reply = self.call(
            req([result], tools=tools, tool_choice={"type": "none"}), sid=sid
        )
        self.assertEqual(reply["content"][0]["text"], "result: done")
        self.assertEqual(self.sent()["tool_choice"]["type"], "none")
        self.assertEqual(self.sent()["tools"], catalog)
        self.assertEqual(self.wire.call_count, 2)

    def test_named_strict_tool_and_image_result_then_auto(self):
        strict = {**TOOL, "strict": True}
        tools = [{**TOOL, "name": "other"}, strict]
        sid, reply = self.call(
            req("lookup batch", tools=tools, tool_choice=CHOICE, temperature=0.21)
        )
        calls = [b for b in reply["content"] if b["type"] == "tool_use"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["name"], "lookup")
        self.assertTrue(self.sent()["tools"][1]["strict"])
        self.assertEqual(self.sent()["tool_choice"]["name"], "mcp__slot__lookup")
        self.assertEqual(self.sent()["thinking"], {"type": "disabled"})
        result = {
            "type": "tool_result",
            "tool_use_id": calls[0]["id"],
            "content": [{"type": "text", "text": "attached"}, IMAGE],
        }
        pid = self.server.saved[sid].terminal.process.pid
        _, last = self.call(
            req([result], tools=tools, tool_choice={"type": "none"}, temperature=0.82),
            sid=sid,
        )
        self.assertEqual(last["stop_reason"], "end_turn")
        self.assertEqual(self.server.saved[sid].terminal.process.pid, pid)
        self.assertEqual(self.sent()["tool_choice"], {"type": "none"})
        self.assertEqual(self.sent()["temperature"], 0.82)
        self.assertIn(PNG, json.dumps(self.sent()["messages"]))
        self.assertEqual(self.wire.call_count, 2)

    def test_allowed_tool_subset_can_return_to_auto_in_both_protocols(self):
        for path in ("chat/completions", "responses"):
            chat = path == "chat/completions"
            functions = [
                {"name": n, "parameters": TOOL["input_schema"]}
                for n in ("other", "lookup")
            ]
            tools = [
                {"type": "function", "function": f}
                if chat
                else {"type": "function", **f}
                for f in functions
            ]
            prompt = "call permitted function"
            selector = {"function": {"name": "lookup"}} if chat else {"name": "lookup"}
            limit = {"mode": "required", "tools": [{"type": "function", **selector}]}
            choice = {
                "type": "allowed_tools",
                **({"allowed_tools": limit} if chat else limit),
            }
            first = {"messages": [user(prompt)]} if chat else {"input": prompt}
            base = {"model": "sonnet", "tools": tools}
            sid, start = self.call({**base, **first, "tool_choice": choice}, path)
            self.assertNotIn("readOnlyHint", json.dumps([start, self.sent()["tools"]]))
            self.assertEqual(
                [t["name"] for t in self.sent()["tools"]], ["mcp__slot__lookup"]
            )
            if chat:
                assistant = start["choices"][0]["message"]
                call = assistant["tool_calls"][0]
                self.assertEqual(call["function"]["name"], "lookup")
                out = {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": "delivered",
                }
                follow = {"messages": [user(prompt), assistant, out]}
            else:
                call = next(v for v in start["output"] if v["type"] == "function_call")
                self.assertEqual(call["name"], "lookup")
                follow = {
                    "previous_response_id": start["id"],
                    "input": [
                        {
                            "type": "function_call_output",
                            "call_id": call["call_id"],
                            "output": "delivered",
                        }
                    ],
                }
            actual, final = self.call({**base, **follow, "tool_choice": "auto"}, path)
            self.assertNotIn("readOnlyHint", json.dumps([final, self.sent()["tools"]]))
            self.assertEqual(sid, actual)
            self.assertIn("result: delivered", json.dumps(final))
            self.assertEqual(
                {t["name"] for t in self.sent()["tools"]},
                {"mcp__slot__lookup", "mcp__slot__other"},
            )

    def test_responses_implicit_tools_follow_only_the_current_response(self):
        tools = [
            {"type": "function", "name": "lookup", "parameters": TOOL["input_schema"]}
        ]
        base = {"model": "sonnet", "metadata": {"user_id": "synthetic-one"}}
        sid, start = self.call(
            {**base, "tools": tools, "tool_choice": "required", "input": "lookup"},
            "responses",
        )
        call = next(v for v in start["output"] if v["type"] == "function_call")
        delta = {
            **base,
            "previous_response_id": start["id"],
            "input": [
                {
                    "type": "function_call_output",
                    "call_id": call["call_id"],
                    "output": "delivered",
                }
            ],
        }
        for invalid in (
            {"tools": []},
            {"metadata": {"user_id": "synthetic-two"}},
            {"metadata": {}},
            {"model": "opus"},
            {"tools": [{**tools[0], "description": "different"}]},
            {"input": [{**delta["input"][0], "call_id": "call_other"}]},
            {"previous_response_id": "resp_unknown"},
        ):
            self.call({**delta, **invalid}, "responses", expect=409)
        self.assertEqual(self.wire.call_count, 1)
        actual, final = self.call(delta, "responses")
        self.assertEqual(sid, actual)
        self.assertEqual(final["tools"], tools)
        self.assertEqual(final["tool_choice"], "auto")
        self.assertIn("result: delivered", json.dumps(final))
        self.call(delta, "responses", expect=409)
        actual, events = self.call(
            {
                **base,
                "input": "history?",
                "stream": True,
                "tools": None,
                "previous_response_id": final["id"],
            },
            "responses",
        )
        self.assertEqual(sid, actual)
        self.assertEqual(events[-1]["type"], "response.completed")
        self.assertEqual(events[-1]["response"]["tools"], tools)
        self.assertEqual(self.wire.call_count, 3)

    def test_options_hit_the_model_and_clear_on_reuse(self):
        sid, _ = self.call(
            req(
                "sample",
                temperature=0.12,
                top_p=0.82,
                top_k=17,
                stop_sequences=["#end"],
                thinking={"type": "enabled", "budget_tokens": 1555},
                service_tier="standard_only",
                speed="standard",
                cache_control={"type": "ephemeral", "ttl": "5m"},
                context_management={"edits": []},
            )
        )
        pid = self.server.saved[sid].terminal.process.pid
        b = self.sent()
        self.assertEqual(b["thinking"]["budget_tokens"], 1555)
        self.assertEqual(b["top_p"], 0.82)
        self.assertEqual(b["top_k"], 17)
        self.assertEqual(b["service_tier"], "standard_only")
        self.assertEqual(b["speed"], "standard")
        self.assertEqual(b["cache_control"]["ttl"], "5m")
        self.assertEqual(b["context_management"], {"edits": []})
        self.assertEqual(b["temperature"], 0.12)
        self.call(req("second"), sid=sid)
        self.assertEqual(pid, self.server.saved[sid].terminal.process.pid)
        self.assertNotIn("budget_tokens", self.sent().get("thinking", {}))
        for field in (
            "temperature",
            "top_k",
            "top_p",
            "stop_sequences",
            "cache_control",
            "service_tier",
            "speed",
        ):
            self.assertNotIn(field, self.sent())
        self.assertEqual(self.wire.call_count, 2)

    def test_stop_sequence_and_cache_breakpoint(self):
        data = {
            "type": "text",
            "text": "abc<end>next",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }
        _, reply = self.call(req([data], stop_sequences=["next", "<end>"]))
        self.assertEqual(reply["content"][0]["text"], "echo: abc")
        self.assertEqual(reply["stop_reason"], "stop_sequence")
        self.assertEqual(reply["stop_sequence"], "<end>")
        self.assertEqual(
            self.sent()["messages"][0]["content"][0]["cache_control"]["ttl"], "1h"
        )
        _, stream = self.call(
            req("another<end>next", stop_sequences=["<end>"], stream=True)
        )
        self.assertEqual(stream[-2]["delta"]["stop_sequence"], "<end>")

    def test_json_schema_stream_and_invalid_reply(self):
        b = req("contract", output_config={"format": FORMAT, "effort": "high"})
        sid, reply = self.call(b)
        self.assertEqual(json.loads(reply["content"][0]["text"]), {"answer": "offline"})
        self.assertEqual(self.sent()["output_config"]["effort"], "high")
        self.assertEqual(self.sent()["output_config"]["format"], FORMAT)
        _, events = self.call({**b, "stream": True}, sid=sid)
        value = "".join(
            e["delta"]["text"] for e in events if e["type"] == "content_block_delta"
        )
        self.assertEqual(json.loads(value), {"answer": "offline"})
        self.wire.return_value = raw_reply('{"answer":42}')
        self.call(b, expect=502)
        _, error = self.call({**b, "stream": True}, expect=502)
        self.assertNotIn("42", json.dumps(error))
        self.assertEqual(self.wire.call_count, 4)

    def test_container_and_task_settings_are_cleared_on_the_next_turn(self):
        budget = {"type": "tokens", "total": 15000, "remaining": 12345}
        container = {
            "id": "container_demo",
            "skills": [{"type": "anthropic", "skill_id": "pdf", "version": "latest"}],
        }
        settings = {"effort": "high", "task_budget": budget}
        sid, first = self.call(
            req("container request", container=container, output_config=settings)
        )
        self.assertEqual(self.sent()["container"], container)
        self.assertEqual(self.sent()["output_config"]["task_budget"], budget)
        self.assertEqual(self.sent()["output_config"]["effort"], "high")
        self.assertEqual(first["id"][:4], "msg_")
        diag = {"previous_message_id": first["id"]}
        self.call(
            req("follow-up", diagnostics=diag, output_config={"effort": "high"}),
            sid=sid,
        )
        self.assertNotIn("container", self.sent())
        self.assertNotIn("task_budget", self.sent().get("output_config", {}))
        self.assertEqual(self.sent()["diagnostics"], diag)

    def test_local_reference_and_pattern_validate_outside_the_worker(self):
        schema = {
            "type": "object",
            "$defs": {"obj": {"type": "string", "pattern": "^offline$"}},
            "properties": {"answer": {"$ref": "#/$defs/obj"}},
            "required": ["answer"],
        }
        b = req(
            "local references",
            output_config={"format": {"type": "json_schema", "schema": schema}},
        )
        self.wire.return_value = raw_reply('{"answer":"offline"}')
        self.call(b)
        self.wire.return_value = raw_reply('{"answer":"wrong"}')
        self.call(b, expect=502)

    def test_long_mcp_tool_name_roundtrips_without_truncation(self):
        first = "mcp__local__" + "x" * 60
        name = first + "y"
        tools = [{**TOOL, "name": n} for n in (first, name)]
        sid, response = self.call(
            req("call it", tools=tools, tool_choice={"type": "tool", "name": name})
        )
        visible = response["content"][0]
        self.assertEqual(visible["name"], name)
        wire = self.sent()
        names = {t["name"] for t in wire["tools"]}
        self.assertEqual(len(names), 2)
        self.assertTrue(all(len(n) <= 64 for n in names))
        self.assertIn(wire["tool_choice"]["name"], names)
        result = {
            "type": "tool_result",
            "tool_use_id": visible["id"],
            "content": "match",
        }
        _, final = self.call(req([result], tools=tools), sid=sid)
        self.assertEqual(final["content"][0]["text"], "result: match")

    def test_wrong_named_call_is_never_published(self):
        self.wire.return_value = (
            {
                "type": "tool_use",
                "id": "toolu_mismatch",
                "name": "mcp__slot__other",
                "input": {},
            },
            [{"type": "input_json_delta", "partial_json": '{"id":"42"}'}],
            "tool_use",
        )
        _, error = self.call(
            req(tools=[TOOL, {**TOOL, "name": "other"}], tool_choice=CHOICE), expect=502
        )
        self.assertNotIn("toolu_", json.dumps(error))
        self.assertEqual(self.wire.call_count, 1)

    def test_early_refusal_has_no_side_effect(self):
        self.call(
            req(
                [
                    {
                        "type": "image",
                        "source": {"type": "url", "url": "http://127.0.0.1/private"},
                    }
                ]
            ),
            expect=400,
        )
        self.call(
            req(tools=[TOOL], tool_choice={"type": "tool", "name": "absent"}),
            expect=400,
        )
        self.call(
            req(
                output_config={
                    "format": {"type": "json_schema", "schema": {"type": "bogus"}}
                }
            ),
            expect=400,
        )
        self.wire.assert_not_called()
