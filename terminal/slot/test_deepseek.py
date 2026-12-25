"""离线回归：原版 CLI 访问回环模拟上游，全程只使用假密钥。"""

import io
import json
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from unittest.mock import patch

import deepseek_check
import gateway
import mock_model
import runtime
from gateway import start_gateway

CLIENT = "local-client-fixture-123"
KEY = "VALID_FAKE_KEY_123"
MODEL = "deepseek-flash"


class DeepSeekTests(unittest.TestCase):
    def serve(self, users=(CLIENT,), **options):
        server = start_gateway(users, port=0, **options)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def request(self, server, path, key=CLIENT, status=200, body=None):
        headers = {"x-api-key": key} if key is not None else {}
        with closing(
            HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        ) as conn:
            if body is None:
                conn.request("GET", path, headers=headers)
            else:
                headers["Content-Type"] = "application/json"
                conn.request("POST", path, json.dumps(body).encode(), headers)
            with conn.getresponse() as response:
                self.assertEqual(response.status, status)
                raw = response.read().decode()
                self.assertNotIn(KEY, raw)
                self.assertNotIn(CLIENT, raw)
                return json.loads(raw)

    def test_health_models_and_local_auth(self):
        server = self.serve(deepseek_key=KEY)
        self.assertEqual(server.server_address[0], "127.0.0.1")
        self.assertEqual(
            self.request(server, "/health", None), {"status": "ok", "mode": "deepseek"}
        )
        models = self.request(server, "/v1/models")
        self.assertEqual(models["first_id"], MODEL)
        self.assertEqual(models["last_id"], MODEL)
        self.assertEqual(
            [(m["id"], m["owned_by"]) for m in models["data"]], [(MODEL, "deepseek")]
        )
        body = {
            "model": MODEL,
            "messages": [{"role": "user", "content": "test"}],
            "max_tokens": 16,
        }
        with patch(
            "runtime.Terminal", side_effect=AssertionError("unexpected CLI")
        ) as launch:
            for invalid in (None, "wrong", KEY):
                with self.subTest(key_present=invalid is not None):
                    self.request(server, "/v1/models", invalid, 401)
                    self.request(server, "/v1/messages", invalid, 401, body)
            launch.assert_not_called()

    def test_bad_or_conflicting_configuration(self):
        for users, options in [
            ([], {"deepseek_key": KEY}),
            ([""], {"deepseek_key": KEY}),
            (["a", "b"], {"deepseek_key": KEY}),
            ([CLIENT], {"deepseek_key": KEY, "base_url": "http://127.0.0.1:1"}),
            *[
                ([CLIENT], {"deepseek_key": k})
                for k in ("", "short", KEY + "\n", "x" * 513)
            ],
        ]:
            with self.assertRaises(ValueError):
                self.serve(users, **options)

    def test_noninteractive_missing_or_invalid_key_stops_before_launch(self):
        for env in ({}, {"DEEPSEEK_API_KEY": ""}, {"DEEPSEEK_API_KEY": "short"}):
            errors = io.StringIO()
            with (
                patch("gateway.sys.argv", ["gateway.py", "--deepseek"]),
                patch("gateway.sys.stdin", io.StringIO()),
                patch("gateway.shutil.which", return_value="/mock/claude"),
                patch("gateway.os.umask"),
                patch("gateway.os.environ", env.copy()),
                patch(
                    "gateway.start_gateway",
                    side_effect=AssertionError("unexpected start"),
                ) as launch,
                patch(
                    "gateway.getpass.getpass",
                    side_effect=AssertionError("unexpected prompt"),
                ),
                redirect_stderr(errors),
                self.assertRaises(SystemExit) as aborted,
            ):
                gateway.main()
            self.assertEqual(aborted.exception.code, 2)
            self.assertIn("DeepSeek", errors.getvalue())
            self.assertNotIn("short", errors.getvalue())
            launch.assert_not_called()

    def test_modes_do_not_share_provider(self):
        body = {
            "model": MODEL,
            "messages": [{"role": "user", "content": "test"}],
            "max_tokens": 16,
        }
        with patch(
            "runtime.Terminal", side_effect=AssertionError("unexpected CLI")
        ) as launch:
            for mode, options in (
                ("live", {}),
                ("demo", {"base_url": "http://127.0.0.1:1"}),
            ):
                with self.subTest(mode=mode):
                    server = self.serve(**options)
                    self.assertIsNone(server.deepseek_key)
                    self.assertEqual(
                        self.request(server, "/health", None)["mode"], mode
                    )
                    self.assertNotIn(
                        MODEL,
                        [m["id"] for m in self.request(server, "/v1/models")["data"]],
                    )
                    self.request(server, "/v1/messages", CLIENT, 400, body)
            launch.assert_not_called()

    def offline(self, reject=False):
        mock = mock_model.start_mock()
        self.addCleanup(mock.server_close)
        self.addCleanup(mock.shutdown)
        url = f"http://127.0.0.1:{mock.server_port}/anthropic"
        original_post = mock_model._MockHandler.do_POST
        original_reply = mock_model._reply
        terminal = runtime.Terminal
        self.headers_seen = []
        self.requests_seen = []
        self.launches = []

        def guard(cmd, cwd, env):
            # Fail closed before spawning any CLI if a regression changes routing.
            self.assertEqual(env.get("ANTHROPIC_BASE_URL"), url)
            self.assertEqual(env.get("ANTHROPIC_AUTH_TOKEN"), KEY)
            self.assertNotIn("ANTHROPIC_API_KEY", env)
            self.assertEqual(env.get("HOME"), cwd)
            self.assertTrue(env.get("CLAUDE_CONFIG_DIR", "").startswith(cwd + "/"))
            self.assertNotIn(CLIENT, str(env))
            self.assertNotIn(KEY, str(cmd))
            self.assertNotIn(CLIENT, str(cmd))
            self.launches.append(cwd)
            return terminal(cmd, cwd, env)

        def capture_post(handler):
            self.headers_seen.append(
                (
                    handler.path.partition("?")[0],
                    handler.headers.get("Authorization") == "Bearer " + KEY,
                    handler.headers.get("x-api-key") is None,
                    CLIENT not in str(handler.headers),
                )
            )
            if reject:
                return handler.send_error(401, "fixture-private-error")
            handler.path = handler.path.removeprefix("/anthropic")
            return original_post(handler)

        def capture_reply(body):
            self.requests_seen.append(body)
            return original_reply(body)

        self.enterContext(patch("runtime.DEEPSEEK_URL", url))
        self.enterContext(patch("runtime.Terminal", guard))
        self.enterContext(
            patch.object(mock_model._MockHandler, "do_POST", capture_post)
        )
        self.enterContext(patch.object(mock_model, "_reply", capture_reply))
        return self.serve(deepseek_key=KEY)

    def check_output(self, server, expected):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            self.assertIs(deepseek_check.run(server.server_port, CLIENT), expected)
        log = stdout.getvalue()
        for private in (
            CLIENT,
            KEY,
            "测试编号",
            "订单号",
            "OK-",
            "fixture-private-error",
        ):
            self.assertNotIn(private, log)
        return log

    def test_real_cli_stream_tool_and_receipt(self):
        server = self.offline()
        log = self.check_output(server, True)
        self.assertEqual(log.count("首字"), 3)
        self.assertEqual(log.count("完整"), 3)
        self.assertIn("自检通过", log)
        self.assertEqual(
            self.headers_seen, [("/anthropic/v1/messages", True, True, True)] * 3
        )
        self.assertEqual(len(self.requests_seen), 3)
        self.assertEqual(len(set(self.launches)), 1)
        for body in self.requests_seen:
            self.assertEqual(body["model"], MODEL)
            self.assertIs(body["stream"], True)
            self.assertEqual(body["thinking"], {"type": "disabled"})
            self.assertIn("mcp__slot__lookup", [t["name"] for t in body["tools"]])
            self.assertNotIn(KEY, str(body))
            self.assertNotIn(CLIENT, str(body))
        first, second, last = self.requests_seen
        self.assertIn("测试编号", str(first["messages"]))
        self.assertIn("测试编号", str(second["messages"]))
        self.assertIn("lookup", str(second["messages"]))
        results = [
            b
            for m in last["messages"]
            if m["role"] == "user"
            for b in mock_model._blocks(m["content"])
            if b["type"] == "tool_result"
        ]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["tool_use_id"], "toolu_probe")
        self.assertRegex(mock_model._text(results[0]["content"]), r"^OK-[a-f0-9]{12}$")
        slots = self.request(server, "/v1/slots")["data"]
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0]["model"], MODEL)

    def test_upstream_rejection_stops_check(self):
        server = self.offline(reject=True)
        log = self.check_output(server, False)
        self.assertIn("自检未通过", log)
        self.assertEqual(len(self.headers_seen), 1)
        self.assertFalse(self.requests_seen)


if __name__ == "__main__":
    unittest.main(verbosity=2)
