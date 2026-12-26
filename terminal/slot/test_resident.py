"""The original CLI is allowed to contact the in-process fixture only."""

import json
import os
import secrets
import sys
import tempfile
import time
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import attach
import mock_model
from gateway import STANDBY_TARGET, start_gateway
from schema import Request, digest

KEY = "slot-" + secrets.token_urlsafe(32)


class Managed(unittest.TestCase):
    def setUp(self):
        self.calls = self.enterContext(
            patch.object(mock_model, "_reply", wraps=mock_model._reply)
        )
        mock = mock_model.start_mock(simulate_cache=True)
        self.addCleanup(mock.server_close)
        self.addCleanup(mock.shutdown)
        self.g = start_gateway(
            [KEY], base_url=f"http://127.0.0.1:{mock.server_port}", port=0
        )
        self.addCleanup(self.g.server_close)
        self.addCleanup(self.g.shutdown)
        self.owner = digest(KEY)

    def wait_for_pool(self):
        self.g.refill.result(timeout=30)
        sessions = self.g.sessions(self.owner)
        blanks = [s for s in sessions if s["turns"] == 0]
        self.assertEqual(len(blanks), STANDBY_TARGET)
        self.assertTrue(all(s["warm"] for s in blanks))
        self.assertTrue(all(s["standby"] == (s["turns"] == 0) for s in sessions))
        self.assertEqual(len({s["pid"] for s in blanks}), STANDBY_TARGET)
        return {s["id"]: s["pid"] for s in blanks}

    def request(self, client, text, *, stream=False, identity=None):
        headers = {"x-api-key": KEY}
        if identity:
            headers["X-Session-ID"] = identity
        client.request(
            "POST",
            "/v1/messages",
            json.dumps(
                {
                    "model": "sonnet",
                    "max_tokens": 4096,
                    "stream": stream,
                    "messages": [{"role": "user", "content": text}],
                }
            ),
            headers,
        )
        with client.getresponse() as response:
            self.assertEqual(response.status, 200)
            sid = response.getheader("X-Session-ID")
            receipt = response.getheader("X-Request-ID")
            self.assertTrue(sid and receipt)
            if stream:
                self.assertTrue(response.chunked)
                events = [
                    json.loads(line[5:])
                    for line in response
                    if line.startswith(b"data:")
                ]
                self.assertEqual(events[-1]["type"], "message_stop")
                result = "".join(e.get("delta", {}).get("text", "") for e in events)
            else:
                result = json.load(response)["content"][0]["text"]
            return sid, receipt, result

    def test_back_to_back_chats_use_separate_prestarted_cli_and_refill(self):
        self.g.enable_resident(self.owner)
        old = self.wait_for_pool()
        with self.g.lock:
            for s in self.g.saved.values():
                s.warm_until = time.monotonic() - 2
                s.deadline = time.monotonic() + 10
        self.g.service_actions()
        self.calls.assert_not_called()
        self.assertTrue(
            all(s["expires_in"] > 1700 for s in self.g.sessions(self.owner))
        )
        with closing(
            HTTPConnection("127.0.0.1", self.g.server_port, timeout=30)
        ) as client:
            first, _, text = self.request(client, "first", stream=True)
            self.assertEqual(text, "echo: first")
            self.assertIn(first, old)
            first_pid = old[first]
            second, _, text = self.request(client, "second")
            self.assertEqual(text, "echo: second")
            self.assertNotEqual(second, first)
            blanks = self.wait_for_pool()
            self.assertNotIn(first, blanks)
            self.assertNotIn(second, blanks)
            self.assertEqual(self.calls.call_count, 2)
            self.assertEqual(self.g.meter.report(self.owner)["totals"]["reused"], 2)
            sid, _, text = self.request(client, "history?", identity=first)
            self.assertEqual((sid, text), (first, "first\nhistory?"))
        with self.g.lock:
            terminal = self.g.saved[first]
            self.assertFalse(
                terminal.standby or terminal.auto_claim or terminal.reserved
            )
            terminal.warm_until = time.monotonic() - 2
            deadline = terminal.deadline
        self.g.service_actions()
        current = {s["id"]: s for s in self.g.sessions(self.owner)}[first]
        self.assertTrue(current["warm"])
        self.assertEqual(current["pid"], first_pid)
        self.assertEqual(deadline, terminal.deadline)
        with self.g.lock:
            terminal.deadline = time.monotonic() - 1
        self.g.service_actions()
        self.assertNotIn(first, self.g.saved)
        self.assertEqual(self.calls.call_count, 3)

    def test_confirmed_login_replaces_only_blank_workers_without_a_guest_restart(self):
        self.g.enable_resident(self.owner)
        pool = self.wait_for_pool()
        with closing(
            HTTPConnection("127.0.0.1", self.g.server_port, timeout=30)
        ) as client:
            first, _, text = self.request(client, "before")
            self.assertEqual(text, "echo: before")
            old = self.wait_for_pool()
            self.g.login.on_confirmed()
            new = self.wait_for_pool()
            self.assertTrue(set(old).isdisjoint(new))
            self.assertTrue(set(old.values()).isdisjoint(new.values()))
            self.assertEqual(self.calls.call_count, 1)
            second, _, text = self.request(client, "after", stream=True)
            self.assertIn(second, new)
            self.assertEqual(text, "echo: after")
            sid, _, text = self.request(client, "history?", identity=first)
            self.assertEqual((sid, text), (first, "before\nhistory?"))
        sessions = {s["id"]: s for s in self.g.sessions(self.owner)}
        self.assertEqual(sessions[first]["pid"], pool[first])
        self.assertEqual(self.calls.call_count, 3)

    def test_http_connection_resets_receipts_streaming_and_authentication(self):
        with closing(
            HTTPConnection("127.0.0.1", self.g.server_port, timeout=30)
        ) as client:
            first, a, _ = self.request(client, "one", stream=True)
            sock = client.sock
            self.assertIsNotNone(sock)
            client.request("GET", "/v1/models", headers={"X-Api-Key": KEY})
            with client.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertIsNone(response.getheader("X-Session-ID"))
                self.assertIsNone(response.getheader("X-Request-ID"))
                self.assertFalse(response.chunked)
                response.read()
            second, b, text = self.request(client, "different")
            self.assertNotEqual(first, second)
            self.assertNotEqual(a, b)
            self.assertEqual(text, "echo: different")
            self.assertIs(client.sock, sock)
            client.request("GET", "/v1/usage")
            with client.getresponse() as response:
                self.assertEqual(response.status, 401)
                self.assertTrue(response.will_close)
                self.assertIsNone(response.getheader("X-Request-ID"))
                response.read()
            self.assertIsNone(client.sock)
        self.assertEqual(self.calls.call_count, 2)

    def test_ambiguous_request_framing_always_closes_connection(self):
        for headers in [
            [("Content-Length", "1")],
            [("Content-Length", "0"), ("Content-Length", "0")],
            [("Transfer-Encoding", "chunked")],
            [("Content-Length", "+0")],
        ]:
            with closing(
                HTTPConnection("127.0.0.1", self.g.server_port, timeout=5)
            ) as client:
                client.putrequest("GET", "/v1/models")
                client.putheader("x-api-key", KEY)
                for name, value in headers:
                    client.putheader(name, value)
                client.endheaders()
                with client.getresponse() as response:
                    self.assertEqual(response.status, 400)
                    self.assertTrue(response.will_close)
                    response.read()
                self.assertIsNone(client.sock)
        self.calls.assert_not_called()

    def test_inline_system_kept_for_first_request_and_history(self):
        options = {
            "model": "sonnet",
            "max_tokens": 4096,
            "system": "base prompt",
            "output_config": {"effort": "medium"},
        }
        user = {"role": "user", "content": "hi"}
        marker = {
            "role": "system",
            "content": [
                {
                    "type": "text",
                    "text": "extra prompt",
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "output_config": {"effort": "medium"},
        }
        first = Request({**options, "messages": [user, marker]})
        marker["content"] = "extra prompt"
        followup = Request(
            {
                **options,
                "messages": [
                    user,
                    marker,
                    {"role": "assistant", "content": "answer"},
                    user,
                ],
            }
        )
        self.assertEqual(first.system, "base prompt\n\nextra prompt")
        self.assertEqual(first.profile, followup.profile)
        self.assertEqual(len(first.messages), 1)
        self.assertEqual(len(followup.messages), 3)
        for bad in (
            {"content": "x" * 64000},
            {"content": "x\0"},
            {"output_config": {"effort": "max"}},
            {"content": [{"type": "image"}]},
        ):
            with self.assertRaises(ValueError):
                Request({**options, "messages": [user, {**marker, **bad}]})

    def test_single_credential_required(self):
        for h in (
            {"Authorization": KEY},
            {"Authorization": "Bearer " + KEY, "x-api-key": KEY},
        ):
            with closing(
                HTTPConnection("127.0.0.1", self.g.server_port, timeout=5)
            ) as conn:
                conn.request("GET", "/v1/usage", headers=h)
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 401)
        self.calls.assert_not_called()

    def test_echo_does_not_print_cli_guidance(self):
        _, deltas, _ = mock_model._reply(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": "<system-reminder>private</system-reminder>hi",
                    }
                ]
            }
        )
        self.assertEqual("".join(d["text"] for d in deltas), "echo: hi")


class GuestTerminal(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Linux guest transport")
    def test_modes_are_distinct(self):
        with patch.object(attach, "ADDRESS", b"\0test-slot-" + os.urandom(12)):
            for native in (True, False):
                with attach.share_local_access(KEY, 8787, native=native):
                    self.assertEqual(attach.current(), (None if native else KEY, 8787))
        with (
            self.assertRaises(ValueError),
            attach.share_local_access("not-a-slot-key", 8787),
        ):
            self.fail("Bad key accepted")

    def test_separate_screen_profiles(self):
        with (
            tempfile.TemporaryDirectory() as home,
            patch.dict(os.environ, {"HOME": home}),
        ):
            folder = attach.private_home(KEY)
            self.assertEqual(attach.private_home(KEY), folder)
            self.assertNotIn(KEY, str(folder))
            self.assertNotEqual(
                attach.private_home("slot-" + secrets.token_urlsafe(32)), folder
            )
            self.assertTrue(folder.is_relative_to(Path(home)))
            self.assertEqual(0o700, folder.stat().st_mode & 0o777)

    def test_native_cli_uses_guest_home_and_no_overrides(self):
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        with (
            tempfile.TemporaryDirectory() as home,
            patch.dict(
                os.environ,
                {
                    "HOME": home,
                    "ANTHROPIC_AUTH_TOKEN": "unused",
                    "CLAUDE_CONFIG_DIR": "/unused",
                    "ANTHROPIC_BASE_URL": "https://invalid.invalid",
                    "CLAUDE_CODE_OAUTH_TOKEN": "unused",
                    "SSH_AUTH_SOCK": "/unused",
                    "LD_PRELOAD": "unused",
                },
            ),
            patch.object(attach, "current", return_value=(None, 8787)),
            patch.object(
                attach.OfficialCLI, "open", return_value=open(os.devnull, "rb")
            ),
            patch.object(attach.os, "isatty", return_value=True),
            patch.object(attach.os, "chdir") as chdir,
            patch.object(attach.os, "execve", side_effect=SystemExit) as run,
            self.assertRaises(SystemExit),
        ):
            attach.main()
        chdir.assert_called_once_with(Path(home) / "workspace")
        executable, args, env = run.call_args.args
        self.assertIsInstance(executable, int)
        self.assertEqual(args, ["/home/slot/.local/bin/claude"])
        self.assertEqual(env["HOME"], home)
        self.assertEqual(
            set(env),
            {"HOME", "PATH", "LANG", "TERM", "COLORTERM", "DISABLE_AUTOUPDATER"},
        )


if __name__ == "__main__":
    unittest.main()
