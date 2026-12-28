"""Offline vm2api option compatibility and optional sandboxed CLI wire checks."""

import copy
import json
import unittest

from openai_compat import Adapter
from runtime import Slot, cli_model_id
from schema import Request
from test_cli_sandbox import SandboxedCli, launch_options


CHAT = "/v1/chat/completions"
RESPONSES = "/v1/responses"
MESSAGES = "/v1/messages"
OFF = {"type": "disabled"}
URL = "https://docs.example.invalid/guide.pdf"
DOTTED_MODELS = (
    ("claude-fable-5.1", "claude-fable-5-1"),
    ("claude-opus-5.5", "claude-opus-5-5"),
    ("claude-opus-5.6", "claude-opus-5-6"),
    ("claude-sonnet-5.6", "claude-sonnet-5-6"),
)


def body(path, **fields):
    prompt = "hello"
    record = {"role": "user", "content": prompt}
    data = {"input": prompt} if path == RESPONSES else {"messages": [record]}
    return {"model": "sonnet", **data, **fields}


def request(path, **fields):
    data = body(path, **fields)
    if path != MESSAGES:
        data = Adapter(path, data).body
    return Request(data, native_cache=True)


def reasoning(path, value):
    if path == CHAT:
        return {"reasoning_effort": value}
    return {"reasoning": {"effort": value}}


def pdf_cases():
    source = {"type": "url", "url": URL}
    yield MESSAGES, {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hello"},
                    {"type": "document", "source": source},
                ],
            }
        ]
    }
    yield RESPONSES, {
        "input": [
            {"type": "input_text", "text": "hello"},
            {"type": "input_file", "file_url": URL},
        ],
    }


def documents(messages):
    return [
        part["source"]
        for message in messages
        if message["role"] == "user" and isinstance(message["content"], list)
        for part in message["content"]
        if part.get("type") == "document"
    ]


class CliOptionTests(unittest.TestCase):
    def test_model_spelling_changes_only_on_the_cli_argument(self):
        for path in (MESSAGES, CHAT, RESPONSES):
            for alias, canonical in DOTTED_MODELS:
                for suffix in ("", "[1m]"):
                    req = request(path, model=alias + suffix)
                    self.assertEqual(req.model, alias + suffix)
                    self.assertEqual(cli_model_id(req.model), canonical + suffix)
                    self.assertEqual(
                        cli_model_id(canonical + suffix), canonical + suffix
                    )
        for model in (
            "claude-opus-5.60", "claude-opus-5.6-20261212", "claude-haiku-5.6",
            "sonnet[1m]", "claude-custom-4.0", "deepseek-flash",
        ):
            self.assertEqual(cli_model_id(model), model)

    def test_off_spellings_switch_thinking_not_cli_effort(self):
        for path in (CHAT, RESPONSES):
            for value in ("none", "off", "disabled", "0", " OFF ", "DisAbLeD"):
                with self.subTest(path=path, value=value):
                    req = request(path, **reasoning(path, value))
                    self.assertIsNone(req.effort)
                    self.assertEqual(json.loads(req.extra), {"thinking": OFF})
            default = request(path, **reasoning(path, None))
            self.assertNotIn("thinking", json.loads(default.extra or "{}"))
            self.assertIsNone(default.effort)
            explicit = request(path, **reasoning(path, "high"))
            self.assertEqual(explicit.effort, "high")

    def test_production_launch_keeps_authorized_model_and_token_budget(self):
        for path in (CHAT, RESPONSES):
            req = request(
                path, model="claude-opus-5.6[1m]", **reasoning(path, "off")
            )
            model, effort, env = launch_options(self, req)
            self.assertEqual(req.model, "claude-opus-5.6[1m]")
            self.assertEqual(model, "claude-opus-5-6[1m]")
            self.assertIsNone(effort)
            self.assertEqual(
                json.loads(env["CLAUDE_CODE_EXTRA_BODY"]), {"thinking": OFF}
            )
        req = request(MESSAGES, max_tokens_to_sample=1536)
        _, _, env = launch_options(self, req)
        self.assertEqual(env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"], "1536")

    def test_disabled_preserves_non_effort_options_and_rejects_conflicts(self):
        budget = {"type": "tokens", "total": 400, "remaining": 50}
        req = request(
            RESPONSES,
            thinking=OFF,
            reasoning_effort="OFF",
            reasoning={"effort": "none"},
            output_config={"task_budget": budget},
        )
        self.assertEqual(
            json.loads(req.extra),
            {"thinking": OFF, "output_config": {"task_budget": budget}},
        )
        for path in (CHAT, RESPONSES):
            for conflict in (
                {"thinking": {"type": "enabled", "budget_tokens": 1024}},
                {"thinking": {"type": "adaptive"}},
                {"thinking": {**OFF, "budget_tokens": 1024}},
                {"effort": "high"},
                {"output_config": {"effort": "medium"}},
            ):
                with self.subTest(path=path, conflict=conflict), self.assertRaises(
                    ValueError
                ):
                    request(path, **reasoning(path, "off"), **conflict)
            for value in (False, 0, [], {}, "minimal", "no", ""):
                with self.subTest(path=path, value=value), self.assertRaises(
                    ValueError
                ):
                    request(path, **reasoning(path, value))
            with self.assertRaisesRegex(ValueError, "Conflicting"):
                request(path, reasoning_effort="off", reasoning={"effort": "low"})
            with self.assertRaises(ValueError):
                request(path, effort="off")
            with self.assertRaises(ValueError):
                request(path, output_config={"effort": "none"})

    def test_legacy_messages_token_limit_is_canonical_without_mutation(self):
        for value, expected in (
            (None, 4096), (1, 1), (" 1536 ", 1536), ("1000000", 1000000),
        ):
            raw = body(MESSAGES, max_tokens_to_sample=value)
            before = copy.deepcopy(raw)
            for native in (True, False):
                req = Request(raw, native_cache=native)
                self.assertEqual(req.tokens, expected)
                self.assertNotIn("max_tokens_to_sample", req.extra)
            self.assertEqual(raw, before)
        for limit in (None, 37):
            req = request(MESSAGES, max_tokens_to_sample="37", max_tokens=limit)
            self.assertEqual(req.tokens, 37)

    def test_legacy_messages_limit_has_the_same_bounds_and_checks(self):
        for value in (
            0, -1, 1000001, True, False, [], {}, 0.1, "1e3", "1.1", "0", "", "00000001",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                request(MESSAGES, max_tokens_to_sample=value)
        for primary in (False, True, 2, "1", 1.0):
            with self.subTest(primary=primary), self.assertRaises(ValueError):
                request(MESSAGES, max_tokens_to_sample=1, max_tokens=primary)
        with self.assertRaises(ValueError):
            Request({"model": "sonnet", "max_tokens_to_sample": 22}, prepare=True)
        with self.assertRaises(ValueError):
            request(
                MESSAGES, max_tokens_to_sample=1024,
                thinking={"type": "enabled", "budget_tokens": 1024},
            )
        for path in (CHAT, RESPONSES):
            with self.assertRaises(ValueError):
                request(path, max_tokens_to_sample=128)

    def test_pdf_url_converts_to_a_single_provider_reference(self):
        for path, fields in pdf_cases():
            with self.subTest(path=path):
                req = request(path, **fields)
                event = Slot.user_event(req.prompt)
                self.assertEqual(
                    documents([event["message"]]), [{"type": "url", "url": URL}]
                )


class CliWireTests(unittest.TestCase):
    def test_cli_receives_only_the_canonical_versions_of_known_aliases(self):
        cli = SandboxedCli(self)
        for alias, canonical in DOTTED_MODELS:
            with self.subTest(model=alias):
                req = request(MESSAGES, model=alias)
                wire = cli.send(Slot.user_event(req.prompt), options=req)
                self.assertEqual(wire["model"], canonical)
                self.assertEqual(req.model, alias)

    def test_cli_sends_requested_options_and_pdf_to_the_loopback_model(self):
        cli = SandboxedCli(self)
        control = request(MESSAGES)
        baseline = cli.send(Slot.user_event(control.prompt), options=control)
        # Claude Code can add a default effort even when thinking is off.
        # The switch must not alter that default or send the literal "none".
        default_effort = baseline.get("output_config", {}).get("effort")
        self.assertNotIn(default_effort, ("none", "off", "disabled", "0"))
        for path, fields in (
            (MESSAGES, {"max_tokens_to_sample": 1536}),
            (CHAT, reasoning(CHAT, " OFF ")),
            (RESPONSES, reasoning(RESPONSES, "none")),
            *pdf_cases(),
        ):
            with self.subTest(path=path, fields=fields):
                req = request(path, **fields)
                wire = cli.send(Slot.user_event(req.prompt), options=req)
                self.assertEqual(wire["max_tokens"], req.tokens)
                self.assertNotIn("max_tokens_to_sample", wire)
                if "reasoning" in fields or "reasoning_effort" in fields:
                    self.assertEqual(wire["thinking"], OFF)
                    self.assertEqual(
                        wire.get("output_config", {}).get("effort"), default_effort
                    )
                if "messages" in fields or "input" in fields:
                    self.assertEqual(
                        documents(wire["messages"]), [{"type": "url", "url": URL}]
                    )


if __name__ == "__main__":
    unittest.main()
