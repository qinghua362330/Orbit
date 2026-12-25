"""Exercise native dispatch without contacting an upstream or reading real account state."""

import os
import tempfile
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

from gateway import local_key, start_gateway
from runtime import Slot
from schema import Request


class StopBeforeExec(Exception):
    pass


class Native(unittest.TestCase):
    def test_cli_owns_auth(self):
        req = Request(
            {
                "model": "sonnet",
                "max_tokens": 300,
                "messages": [{"role": "user", "content": "hi"}],
            }
        )
        slot = Slot("test")
        slot.prefix = ""
        self.addCleanup(slot.close)
        with tempfile.TemporaryDirectory() as home:
            # A native slot must not replace the guest user's home, inspect login
            # state, pass unrelated host secrets, or select a new config profile.
            noisy = {
                "HOME": home,
                "ANTHROPIC_API_KEY": "unused",
                "ANTHROPIC_AUTH_TOKEN": "unused",
                "ANTHROPIC_BASE_URL": "https://invalid.invalid",
                "CLAUDE_CODE_OAUTH_TOKEN": "unused",
                "CLAUDE_CONFIG_DIR": "/unused",
                "SSH_AUTH_SOCK": "unused",
                "CLIENT_SECRET": "unused",
                "HTTP_PROXY": "unused",
            }
            with (
                patch.dict(os.environ, noisy),
                patch("runtime.Terminal", side_effect=StopBeforeExec) as run,
                patch("subprocess.run", side_effect=AssertionError("No preflight")),
            ):
                with self.assertRaises(StopBeforeExec):
                    slot.launch(req, None, 120)
                run.assert_called_once()
                cmd, work, env = run.call_args.args
                self.assertEqual(Path(cmd[0]).name, "claude")
                self.assertIn("--restricted", cmd)
                self.assertIn("--strict-mcp-config", cmd)
                self.assertNotIn("--bare", cmd)
                self.assertNotIn("auth", cmd)
                self.assertEqual(env["HOME"], home)
                self.assertTrue(set(noisy).intersection(env) == {"HOME"})
                self.assertEqual(Path(work), slot.root)
                self.assertEqual(cmd[cmd.index("--tools") + 1], "")

    def test_private_client_key(self):
        with tempfile.TemporaryDirectory() as d:
            directory = Path(d) / "state"
            k = local_key(directory)
            self.assertEqual(k, local_key(directory))
            self.assertRegex(k, r"^slot-[a-zA-Z0-9_-]{43}$")
            (directory / "client-key").chmod(0o644)
            with self.assertRaises(SystemExit):
                local_key(directory)

    def test_local_only(self):
        with self.assertRaises(ValueError):
            start_gateway(["A", "B"], port=0)
        server = start_gateway(["fixture"], port=0)
        try:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            conn.request("GET", "/health")
            res = conn.getresponse()
            self.assertEqual(res.status, 200)
            self.assertIn(b'"live"', res.read())
            conn.close()
        finally:
            server.shutdown()
            server.server_close()
