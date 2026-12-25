"""Additional regression tests for stream ordering and namespaces."""

import unittest

import test_gateway
from openai_compat import Adapter
from test_gateway import TOOL, user


class Extra(unittest.TestCase):
    setUpClass = classmethod(test_gateway.GatewayTests.setUpClass.__func__)
    post = test_gateway.GatewayTests.post

    def test_stream_order(self):
        events = self.post([user("lookup batch")], tools=[TOOL], stream=True)
        indices = [event["index"] for event in events if "index" in event]
        self.assertEqual(indices, sorted(indices))
        self.assertEqual(set(indices), {0, 1, 2})

    def test_namespaces(self):
        tool = {
            "type": "namespace",
            "name": "shop",
            "tools": [
                {"type": "function", "name": "lookup", "parameters": {"type": "object"}}
            ],
        }
        req = {"input": "lookup", "tools": [tool]}
        a = Adapter("/v1/responses", req)
        internal = a.body["tools"][0]["name"]
        out = a.response(
            {
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "name": internal,
                        "id": "call_test",
                        "input": {},
                    }
                ],
            }
        )
        call = out["output"][0]
        self.assertEqual((call["namespace"], call["name"]), ("shop", "lookup"))
        b = Adapter(
            "/v1/responses",
            dict(
                req,
                input=[
                    {"role": "user", "content": "lookup"},
                    call,
                    {
                        "type": "function_call_output",
                        "call_id": "call_test",
                        "output": "ok",
                    },
                ],
            ),
        )
        self.assertEqual(b.body["messages"][1]["content"][0]["name"], internal)


if __name__ == "__main__":
    unittest.main()
