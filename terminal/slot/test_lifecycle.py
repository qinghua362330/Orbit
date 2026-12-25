"""Per-key sessions, expiration, cancellation of abandoned tools, response continuation."""

import json
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection

from gateway import start_gateway
from mock_model import start_mock
from test_openai import TOOLS_RESPONSES


class LifeCycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mock = start_mock()
        cls.addClassCleanup(mock.server_close)
        cls.addClassCleanup(mock.shutdown)
        cls.g = start_gateway(
            {"A": "one-fixture", "B": "one-fixture"},
            base_url=f"http://127.0.0.1:{mock.server_port}",
            port=0,
            tool_timeout=4,
        )
        cls.addClassCleanup(cls.g.server_close)
        cls.addClassCleanup(cls.g.shutdown)

    def send(self, body, user="A"):
        conn = HTTPConnection("127.0.0.1", self.g.server_port, timeout=30)
        try:
            conn.request(
                "POST",
                "/v1/responses",
                json.dumps(body),
                {"Authorization": "Bearer " + user, "Content-Type": "application/json"},
            )
            res = conn.getresponse()
            return res.status, json.loads(res.read())
        finally:
            conn.close()

    def test_previous(self):
        status, a = self.send({"input": "remember 9931"})
        self.assertEqual(status, 200, a)
        follow = {"input": "history?", "previous_response_id": a["id"]}
        self.assertEqual(self.send(follow, "B")[0], 409)
        status, b = self.send(follow)
        self.assertEqual(status, 200, b)
        self.assertIn("9931", b["output"][0]["content"][0]["text"])
        self.assertEqual(self.send(follow)[0], 409)

    def tool(self):
        status, a = self.send({"input": "lookup", "tools": TOOLS_RESPONSES})
        self.assertEqual(status, 200, a)
        return {
            "tools": TOOLS_RESPONSES,
            "previous_response_id": a["id"],
            "input": [
                {
                    "type": "function_call_output",
                    "call_id": a["output"][0]["call_id"],
                    "output": "delivered",
                }
            ],
        }

    def test_racing_tool_results(self):
        follow = self.tool()
        self.assertEqual(self.send(follow, "B")[0], 409)
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(self.send, [follow, follow]))
        self.assertEqual(sorted(r[0] for r in replies), [200, 409], replies)
        reply = next(b for code, b in replies if code == 200)
        self.assertIn("delivered", reply["output"][0]["content"][0]["text"])

    def test_slot_ownership(self):
        def fetch(method, path, owner):
            conn = HTTPConnection("127.0.0.1", self.g.server_port, timeout=10)
            try:
                conn.request(method, path, headers={"x-api-key": owner})
                res = conn.getresponse()
                return res.status, json.loads(res.read())
            finally:
                conn.close()

        follow = self.tool()
        path = "/v1/slots"
        code, body = fetch("GET", path, "A")
        self.assertEqual(code, 200)
        sid = next(s["id"] for s in body["data"] if s["state"] == "waiting_tool")
        self.assertEqual(fetch("GET", path, "B")[1]["data"], [])
        self.assertEqual(fetch("DELETE", path + "/" + sid, "B")[0], 404)
        self.assertEqual(fetch("DELETE", path + "/" + sid, "A")[0], 200)
        self.assertEqual(self.send(follow)[0], 409)

    def test_expiration(self):
        follow = self.tool()
        with self.g.lock:
            s = next(
                x
                for x in self.g.saved.values()
                if x.response_id == follow["previous_response_id"]
            )
            s.deadline = time.monotonic() - 1
            proc = s.terminal.process
        self.g.service_actions()
        self.assertEqual(self.send(follow)[0], 409)
        self.assertIsNotNone(proc.wait(timeout=5))
        self.assertFalse(s.root.exists())


if __name__ == "__main__":
    unittest.main()
