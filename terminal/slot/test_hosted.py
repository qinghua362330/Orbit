"""Exercise hosted search through the installed CLI, with a loopback-only model."""

import json
import unittest
import uuid
from unittest.mock import patch

import mock_model
import test_parity
from gateway import start_gateway
from test_openai import _events

PROMPT = "Use the offline search fixture."
FOLLOW = "Continue using the previous answer."
ANSWER = "离线检索结果"
NEXT = "continued"
URL = "https://example.invalid/offline"
TITLE = "本地测试页"
SERVER_ID = "srvtoolu_01OfflineSearchFixture"
OPAQUE = "b2ZmbGluZS1maXh0dXJl"
QUERY = {"query": "offline example"}
CHOICE = {"type": "tool", "name": "web_search"}
SEARCH = {"type": "web_search_20250305", "name": "web_search"}
BLOCKS = [
    {"type": "server_tool_use", "name": "web_search", "id": SERVER_ID, "input": QUERY},
    {
        "type": "web_search_tool_result",
        "tool_use_id": SERVER_ID,
        "content": [
            {
                "type": "web_search_result",
                "url": URL,
                "title": TITLE,
                "encrypted_content": OPAQUE,
            }
        ],
    },
    {
        "type": "text",
        "text": ANSWER,
        "citations": [
            {
                "type": "web_search_result_location",
                "url": URL,
                "title": TITLE,
                "encrypted_index": OPAQUE,
                "cited_text": "offline excerpt",
            }
        ],
    },
]


def _stream(body):
    """Send genuine Messages event shapes, including split search arguments."""
    last = body["messages"][-1]["content"]
    continuing = FOLLOW in mock_model._visible_input(last)
    blocks = [{"type": "text", "text": NEXT}] if continuing else BLOCKS
    for event in _events(blocks):
        kind = event["type"]
        if kind == "message_start":
            event["message"].update(
                id="msg_" + uuid.uuid4().hex,
                type="message",
                role="assistant",
                content=[],
                model=body["model"],
                stop_reason=None,
                stop_sequence=None,
            )
            event["message"]["usage"]["output_tokens"] = 0
        elif kind == "message_delta":
            event["delta"]["stop_sequence"] = None
            if not continuing:
                event["usage"]["server_tool_use"] = {
                    "web_search_requests": 1,
                    "web_fetch_requests": 0,
                }
        data = json.dumps(event, ensure_ascii=False)
        yield f"event: {kind}\ndata: {data}\n\n".encode()


class _HostedHandler(mock_model._MockHandler):
    def do_POST(self):
        if self.path.partition("?")[0] != "/v1/messages":
            return self.send_error(404)
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 48 * 1024 * 1024:
            return self.send_error(413)
        body = json.loads(self.rfile.read(size))
        self.server.received.append(body)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            for raw in _stream(body):
                self.wfile.write(raw)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


class HostedCLI(unittest.TestCase):
    # Reuse the same loopback client, key and SSE reader as the parity tests.
    call = test_parity.InstalledCLI.call

    @classmethod
    def setUpClass(cls):
        # Replace only the handler registered for this test server. Other
        # concurrent mock servers retain their original response behavior.
        with patch.object(mock_model, "_MockHandler", _HostedHandler):
            cls.mock = mock_model.start_mock()
        cls.mock.received = []
        cls.addClassCleanup(cls.mock.server_close)
        cls.addClassCleanup(cls.mock.shutdown)
        cls.server = start_gateway(
            [test_parity.KEY],
            base_url=f"http://127.0.0.1:{cls.mock.server_port}",
            port=0,
        )
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        self.mock.received.clear()

    def test_programmatic_call_is_bound_to_its_hosted_invocation_and_container(self):
        tool_id = "srvtoolu_program"
        caller = {"type": "code_execution_20260120", "tool_id": tool_id}
        program = {
            "name": "code_execution",
            "type": "server_tool_use",
            "id": tool_id,
            "input": {"code": "fixture"},
        }
        invoke = {
            "name": "mcp__slot__lookup",
            "type": "tool_use",
            "id": "toolu_test",
            "input": {"id": "42"},
            "caller": caller,
        }
        container = {"id": "container_fixture"}

        def stream(body):
            handoff = len(self.mock.received) == 1
            blocks = [program, invoke] if handoff else [{"type": "text", "text": "ack"}]
            for event in _events(blocks, "tool_use" if handoff else "end_turn"):
                kind = event["type"]
                if kind == "message_start":
                    event["message"].update(
                        id="msg_" + uuid.uuid4().hex,
                        type="message",
                        role="assistant",
                        content=[],
                        model=body["model"],
                        stop_reason=None,
                        stop_sequence=None,
                        container=container,
                    )
                    event["message"]["usage"]["output_tokens"] = 0
                yield f"event: {kind}\ndata: {json.dumps(event)}\n\n".encode()

        self.enterContext(patch(__name__ + "._stream", stream))
        tools = [
            {"type": "code_execution_20260521", "name": "code_execution"},
            {**test_parity.TOOL, "allowed_callers": ["code_execution_20260521"]},
        ]
        initial = test_parity.req("test programmatic", tools=tools)
        sid, reply = self.call(initial)
        self.assertEqual(reply["container"], container)
        self.assertEqual(
            self.mock.received[0]["tools"][1]["allowed_callers"],
            ["code_execution_20260521"],
        )
        server, call = reply["content"]
        self.assertEqual(server["id"], caller["tool_id"])
        self.assertEqual(call["name"], "lookup")
        self.assertEqual(call["caller"], caller)
        response = {
            "type": "tool_result",
            "tool_use_id": call["id"],
            "content": "ticket",
        }
        follow = {
            **initial,
            "messages": [
                *initial["messages"],
                {"role": "assistant", "content": reply["content"]},
                test_parity.user([response]),
            ],
        }
        self.call(follow, expect=409)
        self.call({**follow, "container": "other"}, expect=409)
        with patch.dict(call["caller"], tool_id="srvtoolu_other"):
            self.call({**follow, "container": container["id"]}, expect=409)
        with patch.dict(response, content=[test_parity.IMAGE]):
            self.call({**follow, "container": container["id"]}, expect=400)
        skills = [{"skill_id": "other", "type": "custom"}]
        self.call({**follow, "container": {**container, "skills": skills}}, expect=409)
        self.assertEqual(len(self.mock.received), 1)
        same, actual = self.call({**follow, "container": container["id"]})
        self.assertEqual(same, sid)
        self.assertEqual(actual["content"][0]["text"], "ack")
        self.assertEqual(self.mock.received[1]["container"], container["id"])
        self.assertEqual(
            json.dumps(self.mock.received[1]["messages"]).count("ticket"), 1
        )

    def first(self, path, stream):
        body = test_parity.req(PROMPT, stream=stream)
        if path == "messages":
            body.update(tools=[SEARCH], tool_choice=CHOICE)
        elif path == "chat/completions":
            body.update(web_search_options={}, tool_choice="required")
            if stream:
                body["stream_options"] = {"include_usage": True}
        else:
            body.pop("messages")
            body.update(
                input=PROMPT,
                tools=[
                    {
                        "type": "web_search",
                        "filters": {"allowed_domains": ["example.invalid"]},
                    }
                ],
                tool_choice={"type": "web_search"},
                include=["web_search_call.action.sources", "web_search_call.results"],
            )
        sid, reply = self.call(body, path)
        self.assertEqual(len(self.mock.received), 1)
        wire = self.mock.received[0]
        self.assertTrue(wire["stream"])
        self.assertEqual([t["name"] for t in wire["tools"]], ["web_search"])
        self.assertEqual(wire["tools"][0]["type"], SEARCH["type"])
        if path == "responses":
            self.assertEqual(wire["tools"][0]["allowed_domains"], ["example.invalid"])
        expected = {"type": "any"} if path == "chat/completions" else CHOICE
        self.assertEqual(wire["tool_choice"], expected)
        self.assertFalse(self.server.saved[sid].pending)
        if path != "messages":
            data = json.dumps(reply)
            for private in (SERVER_ID, OPAQUE, "encrypted_content", "encrypted_index"):
                self.assertNotIn(private, data)
        return sid, reply, body

    def resume(self, path, sid, body, items):
        # The client resends only what that protocol exposed. Correct history
        # matching must recover the very same CLI without a session header.
        again = {**body, "stream": False}
        again.pop("tool_choice")
        key = "input" if path == "responses" else "messages"
        again[key] = [test_parity.user(PROMPT), *items, test_parity.user(FOLLOW)]
        actual, result = self.call(again, path)
        self.assertEqual(sid, actual)
        self.assertEqual(len(self.mock.received), 2)
        sent = self.mock.received[-1]["messages"]
        history = [m for m in sent if m["role"] == "assistant"]
        self.assertTrue(any(ANSWER in mock_model._text(m["content"]) for m in history))
        if path == "messages":
            text = result["content"][0]["text"]
        elif path == "responses":
            text = result["output"][0]["content"][0]["text"]
        else:
            text = result["choices"][0]["message"]["content"]
        self.assertEqual(text, NEXT)

    def test_messages_blocks_and_history(self):
        sid, reply, body = self.first("messages", False)
        self.assertEqual(reply["usage"]["server_tool_use"]["web_search_requests"], 1)
        self.assertEqual(reply["stop_reason"], "end_turn")
        call, result, text = reply["content"]
        self.assertEqual(call["type"], "server_tool_use")
        self.assertEqual(call["input"], QUERY)
        self.assertEqual(result["type"], "web_search_tool_result")
        self.assertEqual(result["tool_use_id"], call["id"])
        self.assertEqual(result["content"][0]["url"], URL)
        self.assertEqual(text["text"], ANSWER)
        self.assertEqual(text["citations"][0]["url"], URL)
        self.resume(
            "messages", sid, body, [{"role": "assistant", "content": reply["content"]}]
        )

    def test_messages_stream_keeps_citation_and_query_deltas(self):
        _, events, _ = self.first("messages", True)
        starts = [
            e["content_block"] for e in events if e["type"] == "content_block_start"
        ]
        self.assertEqual([b["type"] for b in starts], [b["type"] for b in BLOCKS])
        self.assertEqual(starts[1]["tool_use_id"], starts[0]["id"])
        deltas = [e["delta"] for e in events if e["type"] == "content_block_delta"]
        self.assertEqual(
            json.loads("".join(d.get("partial_json", "") for d in deltas)), QUERY
        )
        self.assertEqual("".join(d.get("text", "") for d in deltas), ANSWER)
        self.assertEqual(
            [d["citation"]["url"] for d in deltas if d["type"] == "citations_delta"],
            [URL],
        )
        self.assertEqual(events[-2]["delta"]["stop_reason"], "end_turn")
        self.assertEqual(
            events[-2]["usage"]["server_tool_use"]["web_search_requests"], 1
        )
        self.assertEqual(events[-1]["type"], "message_stop")

    def test_chat_annotations_and_history(self):
        path = "chat/completions"
        sid, reply, body = self.first(path, False)
        (choice,) = reply["choices"]
        self.assertEqual(choice["finish_reason"], "stop")
        message = choice["message"]
        self.assertNotIn("tool_calls", message)
        self.assertEqual(message["content"], ANSWER)
        self.assertEqual(message["annotations"][0]["url_citation"]["url"], URL)
        self.resume(path, sid, body, [message])

    def test_chat_stream_annotations_and_finish(self):
        _, events, _ = self.first("chat/completions", True)
        choices = [c for e in events for c in e["choices"]]
        parts = [c["delta"] for c in choices]
        self.assertFalse(any("tool_calls" in d for d in parts))
        self.assertEqual("".join(d.get("content", "") for d in parts), ANSWER)
        refs = [
            r["url_citation"]["url"] for d in parts for r in d.get("annotations", [])
        ]
        self.assertEqual(refs, [URL])
        self.assertEqual(choices[-1]["finish_reason"], "stop")
        self.assertGreater(events[-1]["usage"]["total_tokens"], 0)

    def check_output(self, reply):
        self.assertEqual(reply["status"], "completed")
        search, message = reply["output"]
        self.assertEqual(search["type"], "web_search_call")
        self.assertEqual(search["status"], "completed")
        self.assertEqual(search["action"]["query"], QUERY["query"])
        self.assertEqual(search["action"]["sources"], [{"type": "url", "url": URL}])
        self.assertEqual(search["results"][0]["title"], TITLE)
        (text,) = message["content"]
        self.assertEqual(text["text"], ANSWER)
        self.assertEqual(text["annotations"][0]["url"], URL)

    def test_responses_search_and_public_history(self):
        sid, reply, body = self.first("responses", False)
        self.check_output(reply)
        self.resume("responses", sid, body, reply["output"])

    def test_responses_stream_actions_and_citations(self):
        _, events, _ = self.first("responses", True)
        kinds = [e["type"] for e in events]
        self.assertEqual(
            [e["sequence_number"] for e in events], list(range(len(events)))
        )
        self.assertEqual(
            [k for k in kinds if k.startswith("response.web_search_call.")],
            [
                "response.web_search_call.in_progress",
                "response.web_search_call.searching",
                "response.web_search_call.completed",
            ],
        )
        self.assertEqual(
            events[kinds.index("response.output_text.annotation.added")]["annotation"][
                "url"
            ],
            URL,
        )
        self.assertEqual(kinds[-1], "response.completed")
        self.check_output(events[-1]["response"])

    def test_undeclared_hosted_tool_is_rejected(self):
        _, error = self.call(test_parity.req(PROMPT), expect=502)
        self.assertEqual(len(self.mock.received), 1)
        self.assertNotIn(SERVER_ID, json.dumps(error))
        self.assertNotIn(OPAQUE, json.dumps(error))

    def test_no_disallowed_server_calls_sent_in_stream(self):
        _, events = self.call(
            test_parity.req(
                PROMPT, tools=[SEARCH], stream=True, tool_choice={"type": "none"}
            )
        )
        self.assertEqual(events[-1]["type"], "error")
        self.assertNotIn(SERVER_ID, json.dumps(events))
        self.assertNotIn(OPAQUE, json.dumps(events))
