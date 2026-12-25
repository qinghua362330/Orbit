"""Offline tests. No daemon, SSH, credentials, CLI binaries or network required."""

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import prepare_cluster as pc


def encode(value):
    return json.dumps(value).encode()


def archive(role, *, oci=False, wrapper=False, arch="amd64", corrupt="", tagged=False):
    layer = b"synthetic image layer"
    label = "vm2api.terminal." + pc.ROLES[role]
    config = encode({"architecture": arch, "os": "linux", "config": {"Labels": {label: "1"}}})
    config_id = pc.digest(config)
    ids = [config_id]
    files = {}

    def blob(content, kind):
        checksum = pc.digest(content)
        name = "blobs/sha256/" + checksum[7:]
        files[name] = content if corrupt != kind else b"!" + content[1:]
        return name, {"size": len(content), "digest": checksum}

    if oci:
        cfg_name, cfg = blob(config, "config")
        layer_name, desc = blob(layer, "layer")
        _, manifest = blob(encode({"config": cfg, "layers": [desc]}), "manifest")
        ids.append(manifest["digest"])
        if wrapper:
            _, manifest = blob(encode({"manifests": [manifest]}), "wrapper")
            ids.insert(1, manifest["digest"])
        files["index.json"] = encode({"manifests": [manifest]})
    else:
        cfg_name = config_id[7:] + ".json"
        layer_name = "layer/layer.tar"
        files[cfg_name] = config
        files[layer_name] = layer
    files["manifest.json"] = encode([{"Config": cfg_name, "Layers": [layer_name],
                                       "RepoTags": ["private:test"] if tagged else None}])
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as tar:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return output.getvalue(), ids


class BundleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name)
        self.root = self.source / "deployment"
        self.home = self.root / "state/cluster-slots"
        self.worker = self.root / "config/worker"
        self.args = ["--root", str(self.root)]
        self.archives = ["--archives", str(self.source)]
        self.expected = {}
        for role in pc.ROLES:
            data, ids = archive(role, oci=role == "kvm", wrapper=role == "kvm")
            (self.source / (role + ".tar")).write_bytes(data)
            self.expected[role] = ids
        self.out = io.StringIO()
        self.err = io.StringIO()

    def main(self, *args):
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err), \
                patch.object(pc.secrets, "token_urlsafe", return_value="b" * 43):
            pc.main([*self.args, *args])

    def reject(self, *args):
        with self.assertRaises(SystemExit) as error:
            self.main(*args)
        self.assertEqual(error.exception.code, 2)

    def test_offline_round_trip_with_real_worker(self):
        with patch.object(pc.subprocess, "run", side_effect=AssertionError("unexpected CLI")):
            self.main(*self.archives)
            self.main("--verify")
        with patch.dict(os.environ, {"SLOT_VM_HOME": str(self.home),
                         "VM2API_TERMINAL_SECRET_FILE": str(self.worker / "cluster-key")}, clear=True):
            sys.path.insert(0, str(HERE.parents[1] / "terminal"))
            import cluster_worker
            cfg = cluster_worker.configuration(self.home)
            self.assertTrue(cluster_worker.linux_worker.worker_token() == "b" * 43)
        self.assertEqual(cfg["bridges"], str(self.root / "state/data/cluster"))
        for role, item in cfg["images"].items():
            self.assertEqual(item["ids"], self.expected[role])
            self.assertEqual(item["sha256"], pc.digest((self.source / (role + ".tar")).read_bytes())[7:])
            self.assertEqual(Path(item["archive"]), self.home / "images" / (role + ".tar"))
        self.assertNotIn("b" * 43, self.out.getvalue() + self.err.getvalue())
        for path in (self.worker / "cluster-key", self.home / "cluster.json", *self.home.glob("images/*")):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(path.stat().st_nlink, 1)

    def test_existing_files_unchanged(self):
        self.worker.mkdir(parents=True, mode=0o700)
        for directory in (self.root, self.worker.parent):
            directory.chmod(0o700)
        local = self.worker / "key"
        local.write_text("synthetic local")
        self.main(*self.archives)
        originals = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.reject(*self.archives)
        self.assertEqual(local.read_text(), "synthetic local")
        self.assertEqual(originals, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_single_existing_key_prevents_init(self):
        for directory in (self.root, self.worker.parent, self.worker):
            directory.mkdir(0o700)
        key = self.worker / "cluster-key"
        key.write_text("synthetic")
        self.reject(*self.archives)
        self.assertEqual(key.read_text(), "synthetic")
        self.assertFalse((self.home / "cluster.json").exists())

    def test_reject_symlink_or_nonprivate_root(self):
        self.root.symlink_to(self.source)
        self.reject(*self.archives)
        self.root = self.source / "shared"
        self.root.mkdir()
        self.root.chmod(0o755)
        self.args = ["--root", str(self.root)]
        self.reject(*self.archives)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_reject_misleading_images(self):
        bad = [archive("docker")[0], archive("kvm", arch="arm64")[0], archive("kvm", tagged=True)[0]]
        bad.extend(archive("kvm", oci=True, wrapper=True, corrupt=name)[0]
                   for name in ("config", "manifest", "wrapper", "layer"))
        for index, content in enumerate(bad):
            with self.subTest(case=index):
                (self.source / "kvm.tar").write_bytes(content)
                self.reject(*self.archives)
                self.assertFalse((self.worker / "cluster-key").exists())
                self.assertEqual(list(self.home.iterdir()), [])

    def test_archive_hash_checks_unreferenced_changes(self):
        self.main(*self.archives)
        with (self.home / "images/docker.tar").open("ab") as stream:
            stream.write(b"extra")
        self.reject("--verify")
        self.assertIn("SHA-256", self.err.getvalue())

    def test_verify_rejects_swapped_ids_and_does_not_change_files(self):
        self.main(*self.archives)
        config = self.home / "cluster.json"
        synthetic = json.loads(config.read_bytes())
        synthetic["images"]["docker"]["ids"] = self.expected["kvm"]
        config.write_bytes(encode(synthetic))
        self.reject("--verify")
        self.assertEqual(config.read_bytes(), encode(synthetic))

    def test_verify_rejects_truncated_or_exposed_key(self):
        self.main(*self.archives)
        key = self.worker / "cluster-key"
        key.chmod(0o644)
        self.reject("--verify")
        key.chmod(0o600)
        key.write_text("truncated")
        self.reject("--verify")
        self.assertNotIn("truncated", self.err.getvalue())

    def test_docker_cli_fallback_and_digest_only_save(self):
        def fake(command, **kwargs):
            self.assertEqual(command[:3], ["/opt/alternate/docker", "--host", "unix:///run/docker.sock"])
            self.assertNotIn("DOCKER_HOST", kwargs["env"])
            if command[3] == "image":
                if command[4] == "save":
                    kwargs["stdout"].write(b"failed export")
                return subprocess.CompletedProcess(command, 1)
            if command[3] == "inspect":
                role = "kvm" if "kvm" in command[-1] else "docker"
                return subprocess.CompletedProcess(command, 0, (self.expected[role][-1] + "\n").encode())
            self.assertEqual(command[3], "save")
            role = next(role for role in pc.ROLES if command[-1] in self.expected[role])
            kwargs["stdout"].write((self.source / (role + ".tar")).read_bytes())
            return subprocess.CompletedProcess(command, 0)

        with patch.object(pc.subprocess, "run", side_effect=fake) as run:
            self.main("--docker-cli", "/opt/alternate/docker")
            self.assertEqual(run.call_count, 8)
        self.main("--verify")

    def test_docker_cli_detects_changed_image_id(self):
        with self.assertRaisesRegex(ValueError, "ID"):
            pc.inspect_archive(self.source / "docker.tar", "docker", "sha256:" + "0" * 64)

    def test_template_wiring(self):
        unit = (HERE / "vm2api-orbit-cluster-worker.service").read_text()
        for line in ("Environment=VM2API_TERMINAL_PORT=25778",
                     f"Environment=VM2API_TERMINAL_SECRET_FILE={pc.DEFAULT_ROOT}/config/worker/cluster-key",
                     f"Environment=SLOT_VM_HOME={pc.DEFAULT_ROOT}/state/cluster-slots",
                     f"ExecStart=/usr/bin/python3 -IB {pc.DEFAULT_ROOT}/release/terminal/cluster_worker.py"):
            self.assertIn(line, unit.splitlines())
        self.assertNotIn("VM2API_TERMINAL_CLUSTER_", unit)
        self.assertIn("./config/worker:/run/cc-private:ro", (HERE / "compose.yaml").read_text())
        doc = (HERE / "README.md").read_text()
        for setting in ("VM2API_TERMINAL_CLUSTER_PORT=25778",
                        "VM2API_TERMINAL_CLUSTER_SECRET_FILE=/run/cc-private/cluster-key",
                        "VM2API_TERMINAL_PORT=25775",
                        "VM2API_TERMINAL_SECRET_FILE=/run/cc-private/key"):
            self.assertIn(setting, doc.splitlines())


if __name__ == "__main__":
    unittest.main()
