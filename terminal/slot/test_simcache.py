"""验证模拟计数仅随实际匹配的前缀增长，默认上游仍沿用固定用量。"""

import json
import unittest
from contextlib import closing
from http.client import HTTPConnection
from itertools import pairwise

from gateway import start_gateway
from mock_model import _SimulatedCache, start_mock


def user(text):
    return {"role": "user", "content": text}


class SimulatedCacheTests(unittest.TestCase):
    def serve(self, server):
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def test_default_upstream_unchanged(self):
        port = self.serve(start_mock())
        body = {"model": "sonnet", "messages": [user("hello")], "stream": True}
        for _ in range(2):
            with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                conn.request("POST", "/v1/messages", json.dumps(body))
                with conn.getresponse() as response:
                    events = [
                        json.loads(line[5:])
                        for line in response
                        if line.startswith(b"data:")
                    ]
            self.assertEqual(
                events[0]["message"]["usage"], {"input_tokens": 10, "output_tokens": 0}
            )
            self.assertEqual(
                events[-2]["usage"], {"input_tokens": 10, "output_tokens": 3}
            )
            self.assertEqual(events[-1]["type"], "message_stop")

    def test_repeated_input_counts_and_unicode(self):
        cache = _SimulatedCache()
        prompt = "小猫🐈"
        body = {"model": "sonnet", "messages": [user(prompt)]}
        batch = [({}, [{"text": "回"}, {"text": "执🐈"}])]
        initial = cache.usage(body, batch)
        expected = len('["user",[{"text":"小猫🐈","type":"text"}]]'.encode())
        self.assertEqual(
            initial,
            {
                "input_tokens": 4,  # ["sonnet",[]] 共 13 字节
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": (expected + 3) // 4,
                "output_tokens": 3,
            },
        )
        repeated = cache.usage(body, batch)
        self.assertEqual(
            repeated["cache_read_input_tokens"], initial["cache_creation_input_tokens"]
        )
        self.assertEqual(repeated["cache_creation_input_tokens"], 0)
        other_server = _SimulatedCache()
        self.assertEqual(other_server.usage(body, batch), initial)

    def test_exact_prefix_only(self):
        cache = _SimulatedCache()

        def simulate(messages, **fields):
            body = {"model": "sonnet", "messages": messages, **fields}
            return cache.usage(body, [])

        a = user("a")
        b = {"role": "assistant", "content": "answer"}
        c = user("c")
        d = user("d")
        first = simulate([a])
        second = simulate([a, b, c])
        self.assertEqual(
            second["cache_read_input_tokens"], first["cache_creation_input_tokens"]
        )
        # A changed assistant message invalidates everything from that point.
        changed = simulate([a, {**b, "content": "other"}, c])
        self.assertEqual(
            changed["cache_read_input_tokens"], first["cache_creation_input_tokens"]
        )
        mismatch = simulate([d, b, c])
        self.assertEqual(mismatch["cache_read_input_tokens"], 0)
        marked = user(
            [{"type": "text", "text": "a", "cache_control": {"type": "ephemeral"}}]
        )
        same = simulate([marked, b, c, {"role": "assistant", "content": "reply"}, d])
        self.assertEqual(
            same["cache_read_input_tokens"],
            second["cache_read_input_tokens"] + second["cache_creation_input_tokens"],
        )
        for option in (
            {"model": "haiku"},
            {"tools": [{"name": "lookup"}]},
            {"metadata": {"user_id": "another"}},
        ):
            self.assertEqual(
                simulate([a, b, c], **option)["cache_read_input_tokens"], 0
            )
        self.assertEqual(simulate([user("")])["cache_read_input_tokens"], 0)
        self.assertEqual(simulate([user("")])["cache_read_input_tokens"], 0)

    def test_digest_bound_and_eviction(self):
        cache = _SimulatedCache()

        def sample(n):
            return cache.usage(
                {"model": "sonnet", "messages": [user(f"private-text-{n}")]}, []
            )

        for i in range(1025):
            sample(i)
        self.assertEqual(len(cache._keys), 1024)
        self.assertTrue(
            all(
                type(k) is bytes and len(k) == 32 and v is None
                for k, v in cache._keys.items()
            )
        )
        self.assertGreater(sample(1024)["cache_read_input_tokens"], 0)
        self.assertEqual(sample(0)["cache_read_input_tokens"], 0)

    def test_running_cli_sessions_and_usage_report(self):
        upstream = self.serve(start_mock(simulate_cache=True))
        port = self.serve(
            start_gateway(["fixture"], port=0, base_url=f"http://127.0.0.1:{upstream}")
        )
        headers = {"x-api-key": "fixture", "Content-Type": "application/json"}

        def request(path, body=None):
            with closing(HTTPConnection("127.0.0.1", port, timeout=35)) as conn:
                conn.request(
                    "GET" if body is None else "POST",
                    path,
                    None if body is None else json.dumps(body).encode(),
                    headers,
                )
                with conn.getresponse() as response:
                    self.assertIn(response.status, (200, 201))
                    return json.load(response)

        options = {"model": "sonnet", "max_tokens": 512}
        slot = request("/v1/sessions", options)
        headers["X-Session-ID"] = slot["id"]
        usage = []
        for text in ("first", "second", "third"):
            reply = request("/v1/messages", {**options, "messages": [user(text)]})
            usage.append(reply["usage"])
        (updated,) = request("/v1/sessions")["data"]
        self.assertEqual(slot["pid"], updated["pid"])
        self.assertTrue(updated["warm"])
        self.assertEqual(usage[0]["cache_read_input_tokens"], 0)
        self.assertGreater(usage[0]["cache_creation_input_tokens"], 0)
        for previous, current in pairwise(usage):
            self.assertEqual(
                current["cache_read_input_tokens"],
                previous["cache_read_input_tokens"]
                + previous["cache_creation_input_tokens"],
            )
            self.assertGreater(current["cache_creation_input_tokens"], 0)
        report = request("/v1/usage?session=" + slot["id"])
        self.assertEqual(report["totals"]["requests"], 3)
        self.assertEqual(report["totals"]["unknown_usage"], 0)
        self.assertEqual(
            report["totals"]["cache_read_input_tokens"],
            sum(row["cache_read_input_tokens"] for row in usage),
        )
        self.assertGreater(report["totals"]["cache_hit_rate"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
