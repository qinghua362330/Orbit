"""Local SDK integration tests using the real CLI and a loopback mock.
Verified with anthropic==2.25.0 and openai==3.76.1, Python 3.13.
Run python3 -B sdk_check.py with the optional SDKs installed.
"""

import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path

sys.dont_write_bytecode = True
here = Path(__file__).resolve().parent
slot = here if (here / "gateway.py").exists() else here.parent / "outputs" / "slot"
sys.path.insert(0, str(slot))

USER = {"role": "user", "content": "lookup order 42"}
TEXT = {"role": "user", "content": "SDK 雪色 café"}
TOOL = {
    "name": "lookup",
    "description": "Local order lookup",
    "parameters": {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
    },
}
RESULT = "已发货 42"
MODEL = "sonnet"
KEY = "local-integration-test-only"
EXPECTED = "echo: " + TEXT["content"]


class SDKTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import anthropic
        import openai
        from gateway import start_gateway
        from mock_model import start_mock

        print("SDK versions", anthropic.__version__, openai.__version__, flush=True)
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        mock = start_mock()
        stack.callback(mock.server_close)
        stack.callback(mock.shutdown)
        gateway = start_gateway(
            {KEY: "fake-sdk-only"},
            base_url=f"http://127.0.0.1:{mock.server_port}",
            port=0,
            tool_timeout=20,
        )
        stack.callback(gateway.server_close)
        stack.callback(gateway.shutdown)
        base = f"http://127.0.0.1:{gateway.server_port}"
        opts = {"api_key": KEY, "max_retries": 0, "timeout": 35}
        cls.ac = stack.enter_context(
            anthropic.Anthropic(
                base_url=base,
                http_client=anthropic.DefaultHttpxClient(
                    trust_env=False, follow_redirects=False
                ),
                **opts,
            )
        )
        cls.oc = stack.enter_context(
            openai.OpenAI(
                base_url=base + "/v1",
                http_client=openai.DefaultHttpxClient(
                    trust_env=False, follow_redirects=False
                ),
                **opts,
            )
        )

    def test_anthropic_text_stream(self):
        with self.ac.messages.stream(
            model=MODEL, max_tokens=512, messages=[TEXT]
        ) as stream:
            deltas = list(stream.text_stream)
            self.assertEqual("".join(deltas), EXPECTED)
            self.assertGreaterEqual(sum(bool(d) for d in deltas), 2)
            self.assertEqual(stream.get_final_message().stop_reason, "end_turn")
            print("Anthropic text deltas", deltas, flush=True)

    def test_anthropic_tools(self):
        opts = {
            "model": MODEL,
            "max_tokens": 512,
            "tools": [
                {
                    "name": TOOL["name"],
                    "description": TOOL["description"],
                    "input_schema": TOOL["parameters"],
                }
            ],
        }
        for live in (True, False):
            with self.subTest(stream=live):
                if live:
                    with self.ac.messages.stream(messages=[USER], **opts) as stream:
                        first = stream.get_final_message()
                else:
                    first = self.ac.messages.create(messages=[USER], **opts)
                self.assertEqual(first.stop_reason, "tool_use")
                (call,) = first.content
                self.assertEqual((call.name, call.input), ("lookup", {"id": "42"}))
                result = {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call.id,
                            "content": RESULT,
                        }
                    ],
                }
                final = self.ac.messages.create(
                    messages=[
                        USER,
                        {"role": "assistant", "content": first.content},
                        result,
                    ],
                    **opts,
                )
                self.assertEqual(final.content[0].text, "result: " + RESULT)

    def test_chat_text_stream(self):
        with self.oc.chat.completions.stream(
            model=MODEL, messages=[TEXT], stream_options={"include_usage": True}
        ) as stream:
            deltas = [e.delta for e in stream if e.type == "content.delta"]
            self.assertEqual("".join(deltas), EXPECTED)
            self.assertGreaterEqual(sum(bool(d) for d in deltas), 2)
            final = stream.get_final_completion()
            self.assertEqual(final.choices[0].message.content, EXPECTED)
            self.assertGreater(final.usage.total_tokens, 0)
            print("Chat text deltas", deltas, flush=True)

    def test_chat_tools(self):
        opts = {"model": MODEL, "tools": [{"type": "function", "function": TOOL}]}
        for live in (True, False):
            with self.subTest(stream=live):
                if live:
                    with self.oc.chat.completions.stream(
                        messages=[USER], **opts
                    ) as stream:
                        first = stream.get_final_completion()
                else:
                    first = self.oc.chat.completions.create(messages=[USER], **opts)
                choice = first.choices[0]
                self.assertEqual(choice.finish_reason, "tool_calls")
                (call,) = choice.message.tool_calls
                self.assertEqual(
                    (call.function.name, json.loads(call.function.arguments)),
                    ("lookup", {"id": "42"}),
                )
                result = {"role": "tool", "tool_call_id": call.id, "content": RESULT}
                final = self.oc.chat.completions.create(
                    messages=[USER, choice.message, result], **opts
                )
                self.assertEqual(final.choices[0].message.content, "result: " + RESULT)

    def test_responses_text_stream(self):
        with self.oc.responses.stream(model=MODEL, input=[TEXT]) as stream:
            deltas = [e.delta for e in stream if e.type == "response.output_text.delta"]
            self.assertEqual("".join(deltas), EXPECTED)
            self.assertGreaterEqual(sum(bool(d) for d in deltas), 2)
            self.assertEqual(stream.get_final_response().output_text, EXPECTED)
            print("Responses text deltas", deltas, flush=True)

    def test_responses_delta_without_redeclaring_tools(self):
        import openai

        with self.oc.responses.stream(
            model=MODEL, tools=[{"type": "function", **TOOL}], input=[USER]
        ) as stream:
            first = stream.get_final_response()
        (call,) = first.output
        output = {
            "type": "function_call_output",
            "call_id": call.call_id,
            "output": [
                {"type": "input_text", "text": "first"},
                {"type": "input_text", "text": RESULT},
            ],
        }
        delta = {"model": MODEL, "previous_response_id": first.id, "input": [output]}
        final = self.oc.responses.create(**delta)
        self.assertEqual(final.output_text, "result: first\n" + RESULT)
        self.assertEqual([item.name for item in final.tools], [TOOL["name"]])
        with self.assertRaises(openai.ConflictError) as conflict:
            self.oc.responses.create(**delta)
        self.assertEqual(conflict.exception.response.headers["x-should-retry"], "false")
        with self.oc.responses.stream(
            model=MODEL, previous_response_id=final.id, input="again"
        ) as stream:
            self.assertEqual(stream.get_final_response().output_text, "echo: again")

    def test_responses_tools(self):
        opts = {"model": MODEL, "tools": [{"type": "function", **TOOL}]}
        for live in (True, False):
            with self.subTest(stream=live):
                if live:
                    with self.oc.responses.stream(input=[USER], **opts) as stream:
                        first = stream.get_final_response()
                else:
                    first = self.oc.responses.create(input=[USER], **opts)
                (call,) = first.output
                self.assertEqual(
                    (call.name, json.loads(call.arguments)), ("lookup", {"id": "42"})
                )
                result = {
                    "type": "function_call_output",
                    "call_id": call.call_id,
                    "output": RESULT,
                }
                final = self.oc.responses.create(
                    input=[USER, *first.output, result], **opts
                )
                self.assertEqual(final.output_text, "result: " + RESULT)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        path = os.environ["PATH"]
        os.environ.clear()
        os.environ.update(HOME=home, PATH=path, LANG="en_US.UTF-8")
        unittest.main(verbosity=2)
