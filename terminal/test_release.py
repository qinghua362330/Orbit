"""The optional signed release proof never needs a network connection."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import verify_release as proof


class Pin(unittest.TestCase):
    def test_rust_host_can_run_real_attach_entrypoint_in_isolated_python(self):
        # Exercise the shipped file, not the fake vm.py in PTY transport tests.
        # No controlling TTY means it must reach the guard without calling SSH.
        script = Path(__file__).resolve().with_name("vm.py")
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(script), "attach"],
                check=False,
                cwd=tmp,
                env={"HOME": tmp, "SLOT_INSTANCE": "slot", "SLOT_VM_HOME": tmp},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
            )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr.decode().strip(), "需要控制终端。")

    def test_pins_match_manifest(self):
        data = json.loads((proof.RELEASE / "manifest.json").read_bytes())
        entry = data["platforms"][proof.CLI_PLATFORM]
        self.assertEqual(data["version"], proof.CLI_VERSION)
        self.assertEqual(entry["size"], proof.CLI_SIZE)
        self.assertEqual(entry["checksum"], proof.CLI_SHA)
        for platform in ("linux-x64", "linux-arm64"):
            entry = data["platforms"][platform]
            self.assertEqual(proof.PINS[platform], (entry["checksum"], entry["size"]))

    def test_invalid_slot_never_connects(self):
        with patch("vm.guest") as guest:
            for name in ("", "other", "slot/2", "slot0", "slot; command"):
                with self.assertRaises(ValueError):
                    proof.verify_vm(name)
        guest.assert_not_called()

    @unittest.skipUnless(shutil.which("gpg") and shutil.which("gpgv"), "GnuPG")
    def test_offline_signature_and_independent_pin(self):
        proof.verify_manifest()
        with patch.object(proof, "SIGNER", "F" * 40), self.assertRaises(ValueError):
            proof.verify_manifest()
        with patch.object(proof, "CLI_SHA", "0" * 64), self.assertRaises(ValueError):
            proof.verify_manifest()
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "copy"
            shutil.copytree(proof.RELEASE, copy)
            with (copy / "manifest.json").open("ab") as changed:
                changed.write(b" ")
            with self.assertRaises(ValueError):
                proof.verify_manifest(copy)
