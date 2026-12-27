"""本机集成测试：真实 Claude Code CLI + 模拟上游，不需要真实凭据。"""

import json
import unittest
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from gateway import start_gateway
from mock_model import start_mock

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
