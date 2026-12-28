"""Offline only. The synthetic ELF fixtures are never executed."""

import argparse
import contextlib
import hashlib
import io
import json
import os
import stat
import struct
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import prepare_codex as pc


def elf():
    raw = bytearray(128)
    raw[:7] = b"\x7fELF\x02\x01\x01"
    struct.pack_into("<HHIQQ", raw, 16, 3, 62, 1, 0x400078, 64)
    struct.pack_into("<HHH", raw, 52, 64, 56, 1)
    struct.pack_into("<II6Q", raw, 64, 1, 5, 0, 0x400000, 0, len(raw), len(raw), 4096)
    return bytes(raw)


def manifest(data):
    return {
        "repo": "dofastted/vm2api",
        "release": "payload-2030.01.01-codex-kernel-1.0.0",
        "files": [{"asset": pc.NAME, "path": "bin/" + pc.NAME, "size": len(data),
                   "sha256": hashlib.sha256(data).hexdigest()}],
    }


def connection(status, body=b"", headers=None):
    conn = Mock()
    response = io.BytesIO(body)
    response.status = status
    response.getheader = (headers or {}).get
    conn.getresponse.return_value = response
    return conn


class PrepareCodexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.bin = self.base / "release/bin"
        self.target = self.bin / pc.NAME
        self.root = ["--release-root", str(self.bin.parent)]
        self.src = self.base / "source"
        self.source = ["--source", str(self.src)]
        self.data = elf()
        self.src.write_bytes(self.data)
        self.pin = self.base / "payload.json"
        self.pin.write_text(json.dumps(manifest(self.data)))
        self.enterContext(patch.object(pc, "MANIFEST", self.pin))
        self.https = self.enterContext(patch.object(pc.http.client, "HTTPSConnection",
                                                   side_effect=AssertionError("network disabled")))

    def cli(self, *args, fail=False):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            if fail:
                with self.assertRaises(SystemExit) as error:
                    pc.main(args)
                self.assertEqual(error.exception.code, 2)
            else:
                pc.main(args)
        return output.getvalue()

    def test_deployment_manifest(self):
        with patch.object(pc, "MANIFEST", HERE.parent / "payload.json"):
            pin, url = pc.kernel_pin()
        self.assertEqual(pin["path"], "bin/kin-codex-kernel")
        self.assertTrue(url.startswith("https://github.com/dofastted/vm2api/releases/download/"))
        self.assertTrue(url.endswith("/kin-codex-kernel"))

    def test_dry_run_and_idempotence(self):
        self.cli(*self.source, "--check")
        self.cli(*self.root, *self.source, "--check")
        self.cli(*self.root, "--check", fail=True)
        self.assertFalse(self.bin.parent.exists())
        out = self.cli(*self.root, *self.source)
        self.assertIn(hashlib.sha256(self.data).hexdigest(), out)
        before = self.target.stat()
        self.assertEqual(stat.S_IMODE(before.st_mode), 0o755)
        self.assertEqual(before.st_nlink, 1)
        self.assertEqual(self.target.read_bytes(), self.data)
        self.cli(*self.root, "--check")
        self.cli(*self.root, *self.source)
        self.cli(*self.root, "--download")
        self.https.assert_not_called()
        after = self.target.stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
        self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_explicit_source_and_absolute_paths_required(self):
        for args in [[], ["--check"], self.root, self.source, [*self.root, *self.source, "--download"],
                     ["--release-root", "/", *self.source], ["--release-root", "relative", *self.source],
                     [*self.root, "--source", "source"], [*self.root, "--source", str(self.base / "../source")],
                     ["--release-root", str(self.base / "../bad"), *self.source]]:
            with self.subTest(args=args):
                self.cli(*args, fail=True)
        self.assertFalse(self.bin.parent.exists())
        self.https.assert_not_called()

    def test_wrong_size_or_digest_never_creates_destination(self):
        for bad in (b"", self.data[:-1], self.data + b"!", self.data[:-1] + b"!"):
            self.src.write_bytes(bad)
            self.cli(*self.root, *self.source, fail=True)
            self.assertFalse(self.bin.parent.exists())

    def test_untrusted_elf_even_when_the_digest_matches(self):
        for index, value in [(0, 0), (4, 1), (5, 2), (7, 9), (16, 1), (18, 183), (20, 0),
                             (26, 0), (32, 96), (52, 0), (54, 0), (56, 0), (68, 4), (96, 129)]:
            with self.subTest(offset=index):
                bad = self.data[:index] + bytes([value]) + self.data[index + 1:]
                self.pin.write_text(json.dumps(manifest(bad)))
                self.src.write_bytes(bad)
                self.assertIn("ELF", self.cli(*self.root, *self.source, fail=True))
                self.assertFalse(self.target.exists())

    def test_untrusted_manifest_cannot_change_download_or_destination(self):
        for field, value in [("repo", "other/repo"), ("release", "payload-../../bad"),
                             ("release", "payload-v1?foo"), ("asset", "other"), ("path", "../other"),
                             ("sha256", "abc"), ("size", True), ("size", 2**40), ("copies", 2)]:
            with self.subTest(field=field):
                doc = manifest(self.data)
                if field == "copies":
                    doc["files"] *= value
                elif field in ("repo", "release"):
                    doc[field] = value
                else:
                    doc["files"][0][field] = value
                self.pin.write_text(json.dumps(doc))
                self.cli(*self.root, "--download", fail=True)
        self.https.assert_not_called()
        self.assertFalse(self.target.exists())

    def test_refuse_source_links_and_non_files(self):
        alias = self.base / "alias"
        alias.symlink_to(self.src)
        pipe = self.base / "pipe"
        os.mkfifo(pipe)
        hard = self.base / "hard"
        os.link(self.src, hard)
        for source in (self.base, alias, hard, pipe, self.base / "missing"):
            self.cli(*self.root, "--source", str(source), fail=True)
        self.assertFalse(self.target.exists())

    def test_refuse_unsafe_root_parent_bin_or_target(self):
        real = self.base / "real"
        real.mkdir()
        for child in (self.bin.parent, self.bin):
            child.symlink_to(real, target_is_directory=True)
            self.cli(*self.root, *self.source, fail=True)
            child.unlink()
            child.mkdir(mode=0o700)
            child.chmod(0o777)
            self.cli(*self.root, *self.source, fail=True)
            child.chmod(0o700)
        self.assertEqual(list(real.iterdir()), [])
        self.base.chmod(0o777)
        self.cli(*self.root, *self.source, fail=True)
        self.base.chmod(0o700)
        self.target.symlink_to(self.src)
        self.cli(*self.root, *self.source, fail=True)
        self.assertTrue(self.target.is_symlink())
        self.target.unlink()
        os.link(self.src, self.target)
        self.cli(*self.root, "--check", fail=True)
        self.assertEqual(self.src.read_bytes(), self.data)

    def test_refuse_existing_corrupt_or_unsafe_file(self):
        self.bin.mkdir(parents=True)
        for raw, mode in [(b"wrong", 0o755), (self.data, 0o600), (self.data, 0o777), (self.data, 0o4755)]:
            self.target.write_bytes(raw)
            self.target.chmod(mode)
            before = self.target.stat()
            self.cli(*self.root, *self.source, fail=True)
            self.cli(*self.root, "--download", fail=True)
            self.assertEqual(before.st_ino, self.target.stat().st_ino)
            self.assertEqual(before.st_mode, self.target.stat().st_mode)
            self.assertEqual(self.target.read_bytes(), raw)
        self.https.assert_not_called()

    def test_concurrent_install_and_link_race(self):
        args = argparse.Namespace(release_root=self.bin.parent, source=self.src, download=False, check=False)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(pc.prepare, [args] * 8))
        self.assertEqual(sum(msg == "已安装" for msg, _ in results), 1)
        self.assertEqual(self.target.read_bytes(), self.data)
        self.target.unlink()
        link = os.link

        def concurrent_writer(*args, **kwargs):
            self.target.write_bytes(b"concurrent")
            return link(*args, **kwargs)

        with patch.object(pc.os, "link", concurrent_writer):
            self.cli(*self.root, *self.source, fail=True)
        self.assertEqual(self.target.read_bytes(), b"concurrent")
        self.assertEqual(list(self.bin.iterdir()), [self.target])

    def test_redirect_and_download_are_bounded_to_release_hosts(self):
        redirect = connection(302, headers={"Location": "https://release-assets.githubusercontent.com/x?sig=abc"})
        success = connection(200, self.data, {"Content-Length": str(len(self.data))})
        self.https.side_effect = [redirect, success]
        self.cli(*self.root, "--download")
        self.assertEqual(self.https.call_args_list[0].args, ("github.com",))
        self.assertEqual(redirect.request.call_args.args[1], pc.kernel_pin()[1].removeprefix("https://github.com"))
        self.assertEqual(self.https.call_args_list[1].args, ("release-assets.githubusercontent.com",))
        self.assertEqual(success.request.call_args.args[1], "/x?sig=abc")
        self.assertEqual(self.target.read_bytes(), self.data)
        redirect.close.assert_called_once()
        success.close.assert_called_once()

    def test_download_fails_closed_without_leaking_signed_urls(self):
        for location in ("http://objects.githubusercontent.com/x", "https://example.org/x",
                         "https://user@objects.githubusercontent.com/x", "https://objects.githubusercontent.com:443/x",
                         "https://objects.githubusercontent.com.example.org/x", "//example.org/x",
                         "https://objects.githubusercontent.com/bad\r\n", "file:///tmp/file", "https://[invalid"):
            self.https.side_effect = [connection(302, headers={"Location": location + "?sig=private-value"})]
            output = self.cli(*self.root, "--download", fail=True)
            self.assertNotIn("private-value", output)
        for failures in ([connection(404)], [connection(200, self.data, {"Content-Length": "10000"})],
                         [connection(200, self.data[:-1])], [connection(200, self.data + b"!")],
                         [connection(200, b"!" + self.data[1:])], [OSError("private-value")],
                         [connection(307, headers={"Location": "https://objects.githubusercontent.com/x"})
                          for _ in range(4)]):
            self.https.side_effect = failures
            self.assertNotIn("private-value", self.cli(*self.root, "--download", fail=True))
        self.assertFalse(self.bin.parent.exists())


if __name__ == "__main__":
    unittest.main()
