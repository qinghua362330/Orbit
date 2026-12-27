"""Offline checks for the private, non-inference Claude Code usage probe."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import quota
from official import CLI_PATH, IntegrityError

PRIVATE = "synthetic-account-do-not-return"


class Cli:
    """Exercise the actual JSON framing and selector with unbuffered pipes."""

    def __init__(self, command, cwd, env, *, official):
        self.command = command
        self.cwd = Path(cwd)
        self.env = env
        self.official = official
        self.requests = []
        self.closed = False
        read, self.out = os.pipe()
        self.process = SimpleNamespace(stdin=self, stdout=os.fdopen(read, "rb", 0))

    def write(self, raw):
        assert raw.endswith(b"\n") and raw.count(b"\n") == 1
        item = json.loads(raw)
        self.requests.append(item)
        reply = self.respond(item)
        if reply is not None:
            os.write(self.out, reply)
        return len(raw)

    def close(self, *, idle):
        assert not self.closed
        self.closed = True
        self.idle = idle
        self.process.stdout.close()
        os.close(self.out)


def reply(item, data, **changes):
    msg = {"request_id": item["request_id"], "subtype": "success", "response": data}
    msg.update(changes)
    frame = {"type": "control_response", "response": msg}
    return json.dumps(frame).encode() + b"\n"


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.official = object()
        self.env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        self.launcher = self.enterContext(patch("quota.Terminal", side_effect=self.cli))

    def cli(self, *args, **kwargs):
        self.term = Cli(*args, **kwargs)
        self.term.respond = self.respond
        return self.term

    def run_probe(self, respond):
        self.respond = respond
        result = quota.probe(self.official, self.home, self.env)
        self.assertTrue(self.term.closed)
        self.assertFalse(self.term.cwd.exists())
        self.assertNotIn(PRIVATE, json.dumps(result))
        return result

    def test_control_only_in_verified_disposable_guest(self):
        def answer(item):
            if item["request"]["subtype"] == "initialize":
                return b'{"type":"system"}\n' + reply(item, {"account": PRIVATE})
            return b'{"type":"keep_alive"}\n' + reply(
                item,
                {
                    "rate_limits_available": True,
                    "session": {"details": PRIVATE},
                    "behaviors": {"never-expose": PRIVATE},
                    "rate_limits": {
                        "five_hour": {"utilization": 0, "resets_at": None},
                        "seven_day": {
                            "utilization": 0.7,
                            "resets_at": "2026-01-01T00:00:00.123Z",
                        },
                        "seven_day_sonnet": {
                            "utilization": 100,
                            "utilization_precise": 99.8,
                            "resets_at": "2026-01-01T08:00:00+08:00",
                        },
                        "seven_day_opus": {"utilization": 55, "other": PRIVATE},
                        "extra_usage": {"currency": PRIVATE},
                    },
                },
            )

        copy = self.env.copy()
        result = self.run_probe(answer)
        self.assertEqual(
            result,
            {
                "status": "ok",
                "five_hour": {"used_percentage": 0, "resets_at": None},
                "seven_day": {"used_percentage": 0.7, "resets_at": 1767225600},
                "seven_day_sonnet": {"used_percentage": 100, "resets_at": 1767225600},
                "seven_day_opus": {"used_percentage": 55, "resets_at": None},
            },
        )
        self.assertTrue(self.term.idle)
        self.assertIs(self.term.official, self.official)
        self.assertEqual(self.env, copy)
        for key in ("PATH", "HOME", "HTTPS_PROXY"):
            self.assertEqual(self.term.env[key], copy[key])
        self.assertNotIn("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", self.term.env)
        self.assertEqual(self.term.cwd, Path(self.term.env["TMPDIR"]))
        self.assertNotEqual(self.term.cwd, self.home)
        self.assertEqual(self.term.env["CLAUDE_CODE_MAX_RETRIES"], "0")
        self.assertEqual(self.term.command[0], str(CLI_PATH))
        self.assertIn("--restricted", self.term.command)
        self.assertIn("--strict-mcp-config", self.term.command)
        self.assertIn("--disable-slash-commands", self.term.command)
        self.assertIn("--no-session-persistence", self.term.command)
        self.assertNotIn("--resume", self.term.command)
        self.assertNotIn("--mcp-config", self.term.command)
        self.assertEqual(self.term.command[self.term.command.index("--tools") + 1], "")
        self.assertTrue(
            json.loads(self.term.command[self.term.command.index("--settings") + 1])[
                "disableAllHooks"
            ]
        )
        self.assertEqual(
            [item["request"] for item in self.term.requests],
            [
                {"subtype": "initialize"},
                {"subtype": "get_usage", "skip_behaviors": True},
            ],
        )
        self.assertEqual(len({m["request_id"] for m in self.term.requests}), 2)
        for msg in self.term.requests:
            self.assertEqual(set(msg), {"type", "request_id", "request"})
            self.assertEqual(msg["type"], "control_request")

    def test_explicit_usage_keeps_privacy_without_suppressing_plan_lookup(self):
        # 2.1.357 answers get_usage with rate_limits=null when its blanket
        # nonessential-traffic flag is present, even with profile scope.
        def answer(item):
            if item["request"]["subtype"] == "initialize":
                return reply(item, {})
            limits = None
            if "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC" not in self.term.env:
                limits = {"five_hour": {"utilization": 7}}
            return reply(item, {"rate_limits_available": True, "rate_limits": limits})

        forced = (
            "DISABLE_AUTOUPDATER",
            "DISABLE_TELEMETRY",
            "DISABLE_ERROR_REPORTING",
            "DISABLE_FEEDBACK_COMMAND",
            "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY",
            "CLAUDE_CODE_DISABLE_FEATURE_FLAGS",
            "CLAUDE_CODE_DISABLE_FAST_MODE",
            "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL",
        )
        for master in (True, False):
            with self.subTest(master=master):
                if not master:
                    self.env.pop("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")
                    self.env.update(dict.fromkeys(forced, "0"))
                original = self.env.copy()
                result = self.run_probe(answer)
                self.assertEqual(self.env, original)
                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["five_hour"]["used_percentage"], 7)
                self.assertEqual(self.term.env["HTTPS_PROXY"], original["HTTPS_PROXY"])
                for flag in forced:
                    self.assertEqual(self.term.env[flag], "1", flag)
                self.assertEqual(self.term.env["ENABLE_CLAUDEAI_MCP_SERVERS"], "false")
                self.assertEqual(
                    self.term.requests[-1]["request"],
                    {"subtype": "get_usage", "skip_behaviors": True},
                )

    def test_unreadable_windows_are_not_assumed_unused(self):
        for value in [None, False, True, -1, 101, "40", float("nan"), float("inf")]:
            with self.subTest(value=value):
                data = {
                    "rate_limits_available": True,
                    "rate_limits": {
                        "five_hour": {"utilization": value},
                        "seven_day": {"utilization_precise": 17},
                    },
                }
                self.assertEqual(quota._windows(data), quota._empty("unavailable"))
        for value in (
            None,
            0,
            "bad-date",
            "2026-01-01T00:00:00",
            "1970-01-01T00:00:00Z",
            "3000-01-01T00:00:00Z",
        ):
            self.assertIsNone(quota._reset(value))
        for data in [{}, {"rate_limits_available": 1}, {"rate_limits_available": True}]:
            self.assertEqual(quota._windows(data), quota._empty("unavailable"))

    def test_plan_not_supported(self):
        result = self.run_probe(
            lambda req: reply(
                req, {"rate_limits_available": False, "rate_limits": None}
            )
        )
        self.assertEqual(result, quota._empty("unsupported"))

    def test_mismatched_or_unsafe_reply_never_triggers_a_second_request(self):
        for output in [
            b'{"type":"control_request","request":{"subtype":"can_use_tool"}}\n',
            b'{"type":"result"}\n',
            b'{"type":"control_response","response":[]}\n',
            b"not JSON\n",
            reply({"request_id": "wrong"}, {}),
        ]:
            with self.subTest(output=output):
                result = self.run_probe(lambda req: output)
                self.assertEqual(result, quota._empty("unavailable"))
                self.assertFalse(self.term.idle)
                self.assertEqual(len(self.term.requests), 1)

    def test_failure_diagnostic_never_reaches_the_caller(self):
        def answer(item):
            if item["request"]["subtype"] == "initialize":
                return reply(item, {})
            return reply(item, {}, subtype="error", error=PRIVATE)

        self.assertEqual(self.run_probe(answer), quota._empty("unavailable"))
        self.assertFalse(self.term.idle)
        self.assertEqual(len(self.term.requests), 2)

    def test_no_cli_without_a_pin_and_no_fallback_on_rejection(self):
        self.assertEqual(
            quota.probe(None, self.home, self.env), quota._empty("unsupported")
        )
        self.launcher.assert_not_called()
        self.launcher.side_effect = IntegrityError()
        self.assertEqual(
            quota.probe(self.official, self.home, self.env), quota._empty("unavailable")
        )
        self.launcher.assert_called_once()

    def test_output_limit_and_timeout_always_reap_the_terminal(self):
        with patch.object(quota, "MAX_OUTPUT", 150):
            result = self.run_probe(lambda item: reply(item, {}))
            self.assertEqual(result, quota._empty("unavailable"))
            self.assertEqual(len(self.term.requests), 2)
            self.assertFalse(self.term.idle)
        with patch.object(quota, "TIMEOUT", 0.02):
            result = self.run_probe(lambda item: None)
            self.assertEqual(result, quota._empty("timeout"))
            self.assertFalse(self.term.idle)


if __name__ == "__main__":
    unittest.main()
