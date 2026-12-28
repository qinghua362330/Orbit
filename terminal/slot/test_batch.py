import copy
import io
import json
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import bridge
import mock_model

import test_gateway
from test_gateway import TOOL, assistant, result, user


class LocalReaders(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_invalid_or_expired_result_does_not_block_siblings(self):
        inbox = queue.SimpleQueue()
        finished = threading.Event()
        replies = {}

        def receive(req, result=None, error=None):
            replies.setdefault(req["id"], []).append((result, error))
            if len(replies) == 3:
                finished.set()

        with patch.object(bridge, "respond", receive):
            for index in range(3):
                answer = self.root / f"{index}.reply"
                answer.write_text(
                    "{" if index == 1 else '{"content":"ok"}', encoding="utf-8"
                )
                inbox.put((answer, index, time.monotonic() + (5 if index else -1)))
            reader = threading.Thread(
                target=bridge.collect_replies,
                args=(self.root, inbox, False),
                daemon=True,
            )
            reader.start()
            try:
                self.assertTrue(finished.wait(3))
            finally:
                inbox.put(None)
                reader.join(3)
            self.assertFalse(reader.is_alive())
        self.assertEqual(
            replies,
            {
                0: [(None, "Tool relay ended")],
                1: [(None, "Tool relay ended")],
                2: [({"content": "ok"}, None)],
            },
        )

    def test_parallel_calls_share_one_private_reader_and_do_not_run_arguments(self):
        cfg = {"tools": [], "timeout": 5}
        bridge.publish(self.root / "tools.json", cfg)
        requests = [
            {
                "id": i,
                "method": "tools/call",
                "params": {
                    "name": "synthetic",
                    "arguments": {"index": i},
                    "_meta": {"claudecode/toolUseId": str(i)},
                },
            }
            for i in range(32)
        ]
        lines = io.StringIO("".join(json.dumps(v) + "\n" for v in requests))
        with (
            patch.object(bridge.sys, "stdin", lines),
            patch.object(bridge.threading, "Thread") as worker,
        ):
            bridge.serve(self.root)
        worker.assert_called_once()
        worker.return_value.start.assert_called_once_with()
        self.assertIs(worker.call_args.kwargs["target"], bridge.collect_replies)
        files = list(self.root.glob("*.call"))
        self.assertEqual(len(files), 32)
        callbacks = [json.loads(item.read_text()) for item in files]
        self.assertEqual(
            {(r["id"], r["input"]["index"]) for r in callbacks},
            {(str(i), i) for i in range(32)},
        )
        self.assertFalse(list(self.root.glob("*.reply")))

    def test_updated_result_reader_list_acknowledges_only_after_response(self):
        cfg = {"tools": [{"name": "old"}], "timeout": 5, "dynamic": True}
        bridge.publish(self.root / "tools.json", cfg)
        changed = {"tools": [{"name": "new"}], "revision": "local-test"}
        bridge.publish(self.root / "catalog.json", changed)
        lines = io.StringIO('{"id":7,"method":"tools/list"}\n')
        ready = self.root / "tools.ready"

        def receive(req, result):
            self.assertFalse(ready.exists())
            self.assertEqual(req["id"], 7)
            self.assertEqual(result["tools"], bridge.result_readers(changed["tools"]))

        with (
            patch.object(bridge.sys, "stdin", lines),
            patch.object(bridge, "respond", side_effect=receive) as sent,
        ):
            bridge.serve(self.root)
        sent.assert_called_once()
        self.assertEqual(json.loads(ready.read_text()), changed["revision"])
        self.assertEqual(json.loads((self.root / "catalog.json").read_text()), changed)


class Batch(unittest.TestCase):
    setUpClass = classmethod(test_gateway.GatewayTests.setUpClass.__func__)
    post = test_gateway.GatewayTests.post

    def test_private_reader_hints_cannot_mutate_a_tool_declaration(self):
        tools = [{"name": "client", "inputSchema": {"type": "object"}}]
        previous = copy.deepcopy(tools)
        self.assertEqual(
            bridge.result_readers(tools),
            [{**tools[0], "annotations": {"readOnlyHint": True}}],
        )
        self.assertEqual(tools, previous)
        self.assertNotIn("annotations", tools[0])

    def test_private_hints_never_change_the_model_catalog_or_public_stream(self):
        observed = []
        original = mock_model._reply

        def record(body):
            observed.append(body.get("tools", []))
            return original(body)

        with patch.object(mock_model, "_reply", record):
            frames = self.post(
                [user("lookup batch")], tools=[TOOL], stream=True, key=test_gateway.B
            )
        self.assertNotIn("readOnlyHint", json.dumps(frames))
        self.assertEqual(len(observed), 1)
        (tool,) = observed[0]
        self.assertNotIn("readOnlyHint", json.dumps(observed))
        self.assertEqual(tool["name"], "mcp__slot__" + TOOL["name"])
        self.assertEqual(tool["description"], TOOL["description"])
        self.assertEqual(
            tool["input_schema"]["properties"], TOOL["input_schema"]["properties"]
        )

    def test_batch(self):
        msgs = [user("lookup batch")]
        reply = self.post(msgs, tools=[TOOL])
        calls = [b for b in reply["content"] if b["type"] == "tool_use"]
        self.assertEqual([b["input"] for b in calls], [{"id": "42"}, {"id": "43"}])
        msgs.append(assistant(reply))
        self.post([*msgs, result(calls[0]["id"], "only one")], tools=[TOOL], status=409)
        blocks = [
            result(c["id"], "got " + c["input"]["id"])["content"][0]
            for c in reversed(calls)
        ]
        final = self.post([*msgs, user(blocks)], tools=[TOOL])
        text = test_gateway.text_of(final)
        self.assertEqual(text, "result: got 43\ngot 42")


if __name__ == "__main__":
    unittest.main()
