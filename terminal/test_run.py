"""Launcher regression tests use temporary files only, no gateway or database."""

import contextlib
import fcntl
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

with patch.dict(os.environ):
    import run


class LocalService(unittest.TestCase):
    def setUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(run, "STATE", state))
        self.state = state

    def invoke(self, option):
        return subprocess.Popen(
            [sys.executable, "-B", str(Path(run.__file__).resolve()), option],
            env={
                "HOME": str(self.state),
                "SLOT_VM_HOME": str(self.state),
                "PATH": "/usr/bin:/bin",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def test_private_config_is_stable_and_never_printed_to_a_pipe(self):
        data = run.local_config(create=True)
        self.assertEqual(run.local_config(create=True), data)
        self.assertEqual((self.state / "local.json").stat().st_mode & 0o777, 0o600)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(run.StartupError):
            run.show_password(data)
        self.assertFalse(output.getvalue())
        with self.invoke("--password") as process:
            stdout, stderr = process.communicate(timeout=15)
            self.assertNotEqual(process.returncode, 0)
            for value in data.values():
                self.assertNotIn(value, stdout + stderr)

    def test_lost_config_never_reinitializes_an_existing_database(self):
        (self.state / "pg17").mkdir()
        (self.state / "pg17/PG_VERSION").write_text("17\n")
        with self.assertRaises(run.StartupError):
            run.local_config(create=True)
        self.assertFalse((self.state / "local.json").exists())

    def test_gateway_environment_is_explicit(self):
        config = run.local_config(create=True)
        with patch.dict(
            os.environ,
            {
                "ANTHROPIC_API_KEY": "sentinel",
                "HTTP_PROXY": "sentinel",
                "PGHOST": "sentinel",
                "SSH_AUTH_SOCK": "sentinel",
                "DEEPSEEK_API_KEY": "sentinel",
            },
        ):
            env = run.gateway_env(
                8787,
                14321,
                SimpleNamespace(server_port=7777, token="mock-worker"),
                config,
            )
        self.assertEqual(env["HOST"], "127.0.0.1")
        self.assertEqual(env["VM2API_TERMINAL_PORT"], "7777")
        self.assertNotIn("sentinel", env.values())
        self.assertTrue(Path(env["KIN_DATA_DIR"]).is_relative_to(self.state))

    def test_open_and_stop_use_private_lock_only(self):
        lock = self.state / "run.lock"
        lock.touch(mode=0o600)
        with lock.open("r+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            with self.invoke("--open") as process:
                _, stderr = process.communicate(timeout=15)
                self.assertEqual(process.returncode, 0, stderr)
                self.assertEqual(lock.read_bytes(), b"1")
            with self.invoke("--stop") as process:
                try:
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline and lock.read_bytes() != b"s":
                        time.sleep(0.025)
                    self.assertEqual(lock.read_bytes(), b"s")
                    self.assertIsNone(process.poll())
                finally:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                _, stderr = process.communicate(timeout=15)
                self.assertEqual(process.returncode, 0, stderr)
        self.assertFalse((self.state / "pg17").exists())
        with self.invoke("--stop") as process:
            stdout, _ = process.communicate(timeout=15)
            self.assertEqual(process.returncode, 0)
            self.assertIn("未运行", stdout)


if __name__ == "__main__":
    unittest.main()
