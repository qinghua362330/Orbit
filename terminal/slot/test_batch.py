import unittest

import test_gateway
from test_gateway import TOOL, assistant, result, user


class Batch(unittest.TestCase):
    setUpClass = classmethod(test_gateway.GatewayTests.setUpClass.__func__)
    post = test_gateway.GatewayTests.post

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
        self.assertIn("got 42", text)
        self.assertIn("got 43", text)


if __name__ == "__main__":
    unittest.main()
