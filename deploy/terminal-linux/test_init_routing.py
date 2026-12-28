"""Offline Orbit routing seed, preservation and atomicity tests."""

import concurrent.futures
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import init_routing as routing


class RoutingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "orbit"
        self.data = self.root / "state/data"
        self.target = self.data / "routing.json"
        for directory in (self.root, self.root / "state", self.data):
            directory.mkdir(mode=0o700)

    def cli(self, *options):
        return subprocess.run([sys.executable, "-IB", str(HERE / "init_routing.py"),
                               "--root", str(self.root), *options], capture_output=True,
                              text=True, check=False, timeout=15)

    def write(self, raw):
        self.target.write_bytes(raw)
        self.target.chmod(0o600)

    def test_fresh_seed_and_repeat(self):
        run = self.cli()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.target.read_bytes(), routing.TEMPLATE.read_bytes())
        info = self.target.stat()
        self.assertEqual(info.st_nlink, 1)
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        self.assertEqual(info.st_uid, os.geteuid())
        doc = json.loads(self.target.read_bytes())
        self.assertEqual(doc["pool"]["strategy"], "balanced")
        self.assertEqual(doc["pool"]["queue_max"], 50)
        self.assertEqual(doc["pool"]["fallback_wait_timeout_ms"], 30000)
        self.assertEqual(doc["failover"]["max_account_switches"], 3)
        self.assertIs(doc["concurrency"]["small_pool_key_cap"], False)
        self.assertEqual(doc["gemini"]["pool"]["queue_timeout_ms"], 8000)
        self.assertEqual(doc["quota"]["gate_overshoot"], 0.05)
        self.assertTrue({"pro", "max", "default"} <= doc["tiers"].keys())
        run = self.cli("--template", str(self.base / "not-needed"))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.target.stat().st_ino, info.st_ino)
        self.assertEqual(self.target.stat().st_mtime_ns, info.st_mtime_ns)

    def test_migrated_settings_survive_unchanged(self):
        policy = {"strategy": "fill", "queue_max": 7, "queue_timeout_ms": 6000,
                  "max_account_switches": 1}
        vendors = {v: {"scheduler": policy} for v in ("anthropic", "openai", "google")}
        raw = json.dumps({"vendors": vendors, "custom": "synthetic"}).encode()
        self.write(raw)
        self.assertIn("保留", routing.seed(self.root))
        self.assertEqual(self.target.read_bytes(), raw)

    def test_corrupt_or_unknown_existing_file_is_never_overwritten_or_printed(self):
        for raw in (b"", b"broken", b"null", b"{}", b'{"vendors":null}',
                    b'{"vendors":{"anthropic":{"scheduler":"synthetic"}}}', b'{"extra":"synthetic"}'):
            with self.subTest(raw=raw):
                self.write(raw)
                run = self.cli()
                self.assertNotEqual(run.returncode, 0)
                self.assertNotIn("synthetic", run.stderr + run.stdout)
                self.assertEqual(self.target.read_bytes(), raw)

    def test_invalid_or_symlinked_template_and_destination_directory(self):
        wrong = self.base / "wrong"
        wrong.write_text('{"pool":{},"failover":{}}')
        alias = self.base / "alias"
        alias.symlink_to(routing.TEMPLATE)
        for template in (alias, wrong, self.base / "missing"):
            with self.assertRaises((ValueError, OSError)):
                routing.seed(self.root, template)
            self.assertFalse(self.target.exists())
        linked = self.base / "linked-root"
        linked.symlink_to(self.root)
        with self.assertRaises(OSError):
            routing.seed(linked)
        self.assertFalse(self.target.exists())

    def test_insecure_paths_and_dotdot_are_refused(self):
        for directory in (self.root, self.root / "state", self.data):
            directory.chmod(0o755)
            with self.assertRaises(ValueError):
                routing.seed(self.root)
            directory.chmod(0o700)
        for path in (self.root / "state/..", Path("relative"), Path("/")):
            with self.assertRaises(ValueError):
                routing.seed(path)
        self.assertFalse(self.target.exists())
        self.write(routing.TEMPLATE.read_bytes())
        self.target.chmod(0o644)
        with self.assertRaises(ValueError):
            routing.seed(self.root)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o644)

    def test_reject_file_links_and_nonregular_files(self):
        other = self.base / "private"
        other.write_bytes(routing.TEMPLATE.read_bytes())
        other.chmod(0o600)
        for make in (lambda: self.target.symlink_to(other),
                     lambda: self.target.symlink_to(self.base / "missing"),
                     lambda: os.link(other, self.target),
                     lambda: os.mkfifo(self.target)):
            make()
            with self.assertRaises(ValueError):
                routing.seed(self.root)
            self.target.unlink()
        self.assertEqual(other.read_bytes(), routing.TEMPLATE.read_bytes())

    def test_failed_sync_does_not_publish_a_partial_file(self):
        with patch.object(routing.os, "fsync", side_effect=OSError("synthetic")):
            with self.assertRaises(OSError):
                routing.seed(self.root)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_an_uncoordinated_writer_wins_without_being_replaced(self):
        original = os.link

        def race(*args, **kwargs):
            self.write(b"external")
            original(*args, **kwargs)

        with patch.object(routing.os, "link", side_effect=race):
            with self.assertRaises(FileExistsError):
                routing.seed(self.root)
        self.assertEqual(self.target.read_bytes(), b"external")
        self.assertEqual(list(self.data.iterdir()), [self.target])

    def test_parallel_processes_publish_one_complete_file(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            runs = list(pool.map(lambda _: self.cli(), range(8)))
        for run in runs:
            self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(sum("已初始化" in run.stdout for run in runs), 1)
        self.assertEqual(self.target.read_bytes(), routing.TEMPLATE.read_bytes())
        self.assertEqual(list(self.data.iterdir()), [self.target])


if __name__ == "__main__":
    unittest.main()
