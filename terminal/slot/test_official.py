"""Check the executable pin without referring to any login profile."""

import hashlib
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import official
from gateway import start_gateway
from official import IntegrityError, OfficialCLI
from runtime import Failure
from schema import Request, digest


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = folder / "claude"
        self.contents = b"local-release-for-integrity-checks"
        self.path.write_bytes(self.contents)
        self.path.chmod(0o700)
        self.enterContext(
            patch.multiple(
                official,
                CLI_PATH=self.path,
                CLI_SIZE=len(self.contents),
                CLI_SHA=hashlib.sha256(self.contents).hexdigest(),
            )
        )
        self.pin = OfficialCLI()
        self.addCleanup(self.pin.close)

    @unittest.skipUnless(sys.platform == "linux", "inotify cache in the managed guest")
    def test_concurrent_warm_starts_share_one_hash(self):
        with (
            patch("official.hashlib.file_digest", wraps=hashlib.file_digest) as hashed,
            ThreadPoolExecutor(max_workers=8) as pool,
        ):
            list(pool.map(lambda _: self.pin.check(), range(50)))
            self.assertEqual(hashed.call_count, 1)
            old_time = self.path.stat().st_mtime_ns
            self.path.write_bytes(b"x" * len(self.contents))
            os.utime(self.path, ns=(old_time, old_time))
            with self.assertRaises(IntegrityError):
                self.pin.check()
            self.path.write_bytes(self.contents)
            self.pin.check()
            self.assertEqual(hashed.call_count, 3)

    def test_no_change_notifications_means_no_hash_cache(self):
        with (
            patch("official._watch", return_value=None),
            patch("official.hashlib.file_digest", wraps=hashlib.file_digest) as hashed,
        ):
            self.pin.check()
            self.pin.check()
            self.assertEqual(hashed.call_count, 2)
            self.path.write_bytes(b"x" * len(self.contents))
            with self.assertRaises(IntegrityError):
                self.pin.check()

    def test_replacement_is_not_executed(self):
        swapped = self.path.with_name("replacement")
        swapped.write_bytes(b"y" * len(self.contents))
        swapped.chmod(0o700)

        def execute(fd, args, env):
            swapped.replace(self.path)
            self.assertEqual(args, [str(self.path)])
            self.assertFalse(os.get_inheritable(fd))
            self.assertEqual(os.read(fd, len(self.contents)), self.contents)

        with patch("official.os.execve", side_effect=execute) as run:
            self.pin.execute([], {})
            with self.assertRaises(IntegrityError):
                self.pin.execute([], {})
            run.assert_called_once()

    def test_symlinks_fifos_missing_and_writable_files_rejected(self):
        self.path.chmod(0o777)
        with self.assertRaises(IntegrityError):
            self.pin.check()
        self.path.chmod(0o600)
        with self.assertRaises(IntegrityError):
            self.pin.check()
        self.path.chmod(0o700)
        original = self.path.rename(self.path.with_name("old"))
        with self.assertRaises(IntegrityError):
            self.pin.check()
        self.path.symlink_to(original)
        with self.assertRaises(IntegrityError):
            self.pin.check()
        self.path.rename(self.path.with_name("link"))
        os.mkfifo(self.path)
        with self.assertRaises(IntegrityError):
            self.pin.check()

    def test_invalid_installation_does_not_claim_or_charge_a_turn(self):
        self.pin.check()
        self.path.write_bytes(b"changed")
        key = "local-test"
        server = start_gateway(
            [key],
            port=0,
            official=self.pin,
            base_url="http://127.0.0.1:1",
            history_dir=self.path.parent / "history",
        )
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        owner = digest(key)
        with patch("runtime.Terminal") as runner, self.assertRaises(Failure) as error:
            server.prepare_session(owner, {})
        runner.assert_not_called()
        self.assertEqual(error.exception.code, 503)
        self.assertEqual(server.overview(owner)["history"]["total"], 0)
        self.assertFalse(server.running or server.saved)


@unittest.skipUnless(
    sys.platform == "linux" and official.CLI_PATH.is_file(),
    "requires the managed Linux guest",
)
class ManagedGuestTests(unittest.TestCase):
    def test_pinned_cli_with_no_path_lookup_or_inference(self):
        from runtime import Slot

        pin = OfficialCLI()
        self.addCleanup(pin.close)
        slot = Slot("verification", official=pin)
        self.addCleanup(slot.close)
        req = Request({"model": "sonnet", "max_tokens": 4096}, prepare=True)
        slot.warming = True
        with patch(
            "shutil.which", side_effect=AssertionError("Unexpected PATH lookup")
        ):
            slot.launch(req, "http://127.0.0.1:1", 5)
        proc = slot.terminal.process
        root = Path(f"/proc/{proc.pid}")
        self.assertTrue((root / "exe").samefile(official.CLI_PATH))
        self.assertEqual(proc.args[0], str(official.CLI_PATH))
        self.assertNotIn("--cli-fd", " ".join(proc.args))
        self.assertEqual(proc.args[proc.args.index("--tools") + 1], "")
        self.assertIn("--restricted", proc.args)
        self.assertNotIn("--system-prompt-file", proc.args)
        self.assertNotIn("--mcp-config", proc.args)
        self.assertTrue(slot.cli_idle)


if __name__ == "__main__":
    unittest.main()
