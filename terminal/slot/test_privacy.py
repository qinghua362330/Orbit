"""Offline coverage for the policy file and official CLI child environments."""

import fcntl
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import attach
import browserlogin
import privacy
import runtime
from runtime import Failure
from schema import Request

FLAGS = {
    "disable_nonessential_traffic": "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    "disable_telemetry": "DISABLE_TELEMETRY",
    "disable_error_reporting": "DISABLE_ERROR_REPORTING",
    "disable_feedback_survey": "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY",
    "disable_feedback_command": "DISABLE_FEEDBACK_COMMAND",
}
DEFAULT = dict.fromkeys(FLAGS, True) | {"revision": 0}
OPEN = dict.fromkeys(FLAGS, False) | {"revision": 0}


def request():
    return Request(
        {
            "model": "sonnet",
            "max_tokens": 300,
            "messages": [{"role": "user", "content": "test"}],
        }
    )


class GuestPrivacy(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.home / ".orbit-privacy.json"
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))

    def assertFailure(self, code, func, *args):
        with self.assertRaises(Failure) as caught:
            func(*args)
        self.assertEqual(caught.exception.code, code)

    def assertFlags(self, env, *enabled):
        self.assertEqual(env["DISABLE_AUTOUPDATER"], "1")
        actual = {k: env[v] for k, v in FLAGS.items() if v in env}
        self.assertEqual(actual, dict.fromkeys(enabled, "1"))
        self.assertNotIn("CLAUDE_CODE_ENABLE_TELEMETRY", env)

    def test_default_and_all_independent_switches(self):
        self.assertEqual(privacy.read_policy(), DEFAULT)
        self.assertFalse(self.file.exists())
        original = dict.fromkeys(FLAGS.values(), "untrusted") | {"LANG": "C"}
        self.assertFlags(privacy.apply(original), *FLAGS)
        previous = DEFAULT
        for switch in [None, *FLAGS]:
            value = OPEN | {"revision": previous["revision"]}
            if switch:
                value[switch] = True
            previous = privacy.write_policy(value)
            self.assertEqual(previous["revision"], value["revision"] + 1)
            self.assertEqual(privacy.read_policy(self.home), previous)
            expected = [switch] if switch else []
            if switch == "disable_nonessential_traffic":
                expected = list(FLAGS)
            env = privacy.apply(original, self.home)
            self.assertFlags(env, *expected)
            self.assertEqual(env["LANG"], "C")
        self.assertEqual(
            original, dict.fromkeys(FLAGS.values(), "untrusted") | {"LANG": "C"}
        )

    def test_private_per_guest_and_stale_write(self):
        config = self.home / ".claude" / "settings.json"
        config.parent.mkdir()
        config.write_text("unchanged")
        saved = privacy.write_policy(OPEN, self.home)
        self.assertEqual(saved, OPEN | {"revision": 1})
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.file.stat().st_nlink, 1)
        self.assertEqual(config.read_text(), "unchanged")
        self.assertFailure(409, privacy.write_policy, DEFAULT)
        self.assertEqual(privacy.read_policy(), saved)
        with tempfile.TemporaryDirectory() as other:
            self.assertEqual(privacy.read_policy(other), DEFAULT)
            self.assertFlags(privacy.apply({}, other), *FLAGS)

    def test_request_types_and_no_unknown_keys(self):
        for value in [
            None,
            [],
            {},
            dict.fromkeys(FLAGS, True),
            OPEN | {"env": {}},
            OPEN | {"revision": 1 << 53},
            OPEN | {"revision": -1},
            OPEN | {"revision": 0.0},
            OPEN | {"revision": False},
            *(OPEN | {key: x} for key in FLAGS for x in (1, 0, None, "false")),
        ]:
            with self.subTest(value=value):
                self.assertFailure(400, privacy.write_policy, value)
                self.assertFalse(self.file.exists())

    def test_corrupt_permissions_and_file_types_fail_closed(self):
        def blocked():
            self.assertFailure(503, privacy.read_policy)
            self.assertFailure(503, privacy.write_policy, OPEN)
            self.assertFlags(privacy.apply({}), *FLAGS)

        raw = json.dumps(OPEN).encode()
        for data in (
            b"{}",
            b"[]",
            b"{",
            b"\xff",
            raw[:-1] + b',"revision":0}',
            raw + b" " * 4096,
            b"[" * 1300 + b"]" * 1300,
        ):
            with self.subTest(length=len(data)):
                self.file.write_bytes(data)
                self.file.chmod(0o600)
                blocked()
                self.assertEqual(self.file.read_bytes(), data)
        self.file.write_bytes(raw)
        self.file.chmod(0o644)
        blocked()
        other = self.home / "other"
        self.file.rename(other)
        other.chmod(0o600)
        self.file.symlink_to(other)
        blocked()
        self.assertTrue(self.file.is_symlink())
        self.file.unlink()
        self.file.hardlink_to(other)
        blocked()
        self.file.unlink()
        self.assertEqual(other.read_bytes(), raw)
        os.mkfifo(self.file, 0o600)
        blocked()
        self.assertTrue(stat.S_ISFIFO(self.file.lstat().st_mode))
        self.file.unlink()
        self.file.mkdir()
        blocked()
        self.assertTrue(self.file.is_dir())
        self.file.rmdir()
        linked = self.home / "link"
        linked.symlink_to(self.home, target_is_directory=True)
        self.assertFailure(503, privacy.read_policy, linked)
        self.assertFailure(503, privacy.write_policy, OPEN, linked)

    def test_atomic_short_or_failed_write_preserves_previous_snapshot(self):
        saved = privacy.write_policy(DEFAULT)
        before = self.file.read_bytes()
        for method, kwargs in (
            ("write", {"return_value": 1}),
            ("fsync", {"side_effect": OSError}),
            ("replace", {"side_effect": OSError}),
        ):
            with (
                self.subTest(method=method),
                patch.object(privacy.os, method, **kwargs),
            ):
                self.assertFailure(503, privacy.write_policy, OPEN | {"revision": 1})
            self.assertEqual(self.file.read_bytes(), before)
            self.assertEqual(privacy.read_policy(), saved)
            self.assertEqual(list(self.home.iterdir()), [self.file])

    def test_revision_conflict_has_only_one_winner(self):
        barrier = threading.Barrier(6)

        def submit(i):
            barrier.wait(timeout=5)
            try:
                return privacy.write_policy(OPEN | {"disable_telemetry": bool(i % 2)})
            except Failure as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=6) as pool:
            replies = list(pool.map(submit, range(6)))
        self.assertEqual(replies.count(409), 5)
        self.assertIn(privacy.read_policy(), replies)
        self.assertEqual(privacy.read_policy()["revision"], 1)

    def test_busy_directory_fails_closed_without_hanging_or_writing(self):
        saved = privacy.write_policy(OPEN)
        fd = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        # A regression to an unbounded lock must fail the test, not hang CI.
        watchdog = threading.Timer(2, fcntl.flock, args=(fd, fcntl.LOCK_UN))
        watchdog.start()
        try:
            self.assertLessEqual(privacy._LOCK_TIMEOUT, 0.5)
            with patch.object(privacy, "_LOCK_TIMEOUT", 0.035):
                self.assertFailure(503, privacy.read_policy)
                self.assertFailure(503, privacy.write_policy, DEFAULT | {"revision": 1})
                self.assertFlags(privacy.apply({}), *FLAGS)
        finally:
            watchdog.cancel()
            watchdog.join()
            fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(privacy.read_policy(), saved)
        self.assertFlags(privacy.apply({}))

    def test_short_contention_retries_the_same_operation(self):
        flock = fcntl.flock

        def temporary_contention(fd, flags):
            self.assertTrue(flags & fcntl.LOCK_NB)
            if attempt.call_count < 3:
                raise BlockingIOError
            return flock(fd, flags)

        with patch.object(fcntl, "flock", side_effect=temporary_contention) as attempt:
            saved = privacy.write_policy(OPEN)
        self.assertEqual(attempt.call_count, 3)
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(privacy.read_policy(), saved)

    def test_readers_only_see_complete_revisions_during_replacement(self):
        barrier = threading.Barrier(4)

        def check():
            barrier.wait(timeout=5)
            for _ in range(40):
                snapshot = privacy.read_policy()
                rev = snapshot["revision"]
                expected = OPEN if rev % 2 else DEFAULT
                self.assertEqual(snapshot, expected | {"revision": rev})

        with ThreadPoolExecutor(max_workers=3) as pool:
            readers = [pool.submit(check) for _ in range(3)]
            barrier.wait(timeout=5)
            for rev in range(16):
                new = DEFAULT if rev % 2 else OPEN
                privacy.write_policy(new | {"revision": rev})
            for reader in readers:
                reader.result()

    def test_native_attach_and_login_use_the_same_policy(self):
        privacy.write_policy(OPEN | {"disable_feedback_survey": True})
        with (
            patch.object(attach, "current", return_value=(None, 8787)),
            patch.object(attach.os, "umask"),
            patch.object(attach.os, "isatty", return_value=True),
            patch.object(attach.os, "chdir"),
            patch.object(attach.OfficialCLI, "execute") as invoke,
        ):
            attach.main()
        self.assertFlags(invoke.call_args.args[1], "disable_feedback_survey")
        login = browserlogin.Login(home=self.home, command=["mock-only"])
        item = browserlogin.Attempt(False, "", "http://127.0.0.1:3128")
        login.current = item
        with (
            patch("browserlogin.subprocess.run") as status,
            patch("browserlogin.subprocess.Popen") as spawn,
            patch.object(login, "_read_url", return_value="fixture"),
        ):
            status.return_value.returncode = 1
            status.return_value.stdout = b'{"loggedIn":false}'
            login._begin(item, threading.Event())
        for call in (status, spawn):
            self.assertFlags(call.call_args.kwargs["env"], "disable_feedback_survey")
            self.assertEqual(call.call_args.kwargs["env"]["HTTPS_PROXY"], item.proxy)

    def test_api_reuses_same_policy_and_resumes_after_change(self):
        req = request()
        slot = runtime.Slot("fixture", official=object())
        self.addCleanup(slot.close)
        with patch.object(runtime, "Terminal") as run, patch.object(slot, "feed"):
            run.return_value.process.poll.return_value = None
            slot.launch(req, None, 120)
            self.assertFlags(run.call_args.args[2], *FLAGS)
            self.assertEqual(slot.privacy_revision, 0)
            slot.prefix = "stored"
            slot.warm_until = time.monotonic() + 60
            slot.launch(req, None, 120)
            self.assertEqual(run.call_count, 1)
            privacy.write_policy(OPEN | {"disable_error_reporting": True})
            slot.launch(req, None, 120)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(slot.privacy_revision, 1)
            self.assertIn("--resume", run.call_args.args[0])
            self.assertFlags(run.call_args.args[2], "disable_error_reporting")
            self.file.write_bytes(b"{")
            slot.launch(req, None, 120)
            self.assertEqual(run.call_count, 3)
            self.assertFlags(run.call_args.args[2], *FLAGS)

    def test_demo_and_deepseek_ignore_native_preferences(self):
        privacy.write_policy(OPEN)
        for base, key in [("http://127.0.0.1:1234", None), (None, "fixture")]:
            req = request()
            slot = runtime.Slot("fixture", official=object())
            self.addCleanup(slot.close)
            with patch.object(runtime, "Terminal") as run, patch.object(slot, "feed"):
                slot.launch(req, base, 120, key)
                env = run.call_args.args[2]
                self.assertEqual(env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
                self.assertEqual(env["DISABLE_AUTOUPDATER"], "1")
                self.assertIsNone(slot.privacy_revision)


if __name__ == "__main__":
    unittest.main()
