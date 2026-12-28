"""Orbit node/worker contract without Docker, a listening port or an account."""

import contextlib
import hashlib
import http.client
import json
import os
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cluster_engine as ce
import cluster_worker as service
import fleet
import offline
import worker

ENGINE = "synthetic-engine-0001"
FOREIGN = "synthetic-engine-0002"
CID = "c" * 64
IMAGE = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
ADMIN = "synthetic-controller-credential"
UPSTREAM = "synthetic-upstream-credential"
REQUEST = {"name": "测试", "mode": "native", "node_id": "node-a", "runtime_type": "kvm"}
HOST = "127.0.0.1:25779"


def option(args, name):
    return [args[i + 1] for i, value in enumerate(args) if value == name]


def proof(guest):
    return {
        **guest.hardware,
        "boot_id": str(uuid.uuid4()),
        "kvm": True,
        "qmp": {"present": True, "enabled": True},
    }


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.archive = self.root / "image.tar"
        self.archive.write_bytes(b"offline image payload")
        self.archive.chmod(0o600)
        self.image = {
            "ids": [IMAGE, OTHER],
            "archive": str(self.archive),
            "sha256": hashlib.sha256(self.archive.read_bytes()).hexdigest(),
        }
        self.cfg = {
            "namespace": "0123456789abcdef",
            "bridges": str(self.root / "bridges"),
            "images": {"docker": self.image, "kvm": self.image},
        }
        fleet.write_private(self.root / "cluster.json", json.dumps(self.cfg))
        self.enterContext(patch.object(ce, "DOCKER", "/no/real/docker"))
        self.enterContext(patch.object(fleet.vm, "STATE", self.root))
        # Fail even if a test inadvertently reaches an unmocked transport.
        self.run = self.enterContext(
            patch.object(
                subprocess, "run", side_effect=AssertionError("unexpected run")
            )
        )
        self.spawn = self.enterContext(
            patch.object(
                subprocess, "Popen", side_effect=AssertionError("unexpected process")
            )
        )
        self.execve = self.enterContext(patch.object(os, "execve"))
        self.registry = service.ClusterFleet(self.root)

    def reserve(self, **changes):
        with patch.object(ce.Engine, "identifier", return_value=ENGINE):
            return self.registry.reserve_slot({**REQUEST, **changes})

    def saved(self, **changes):
        machine = self.reserve(**changes)
        with patch.object(machine, "start"):
            self.registry.finish(
                machine.spec["id"],
                True,
                machine.reservation_id,
                changes.get("upstream_key"),
            )
        return machine

    def invalid(self, code, fn, *args, **kwargs):
        with self.assertRaises(fleet.Invalid) as err:
            fn(*args, **kwargs)
        self.assertEqual(err.exception.code, code)


class Placement(Case):
    def test_selection_and_hardware_are_stable_and_per_slot(self):
        a = self.saved(machine={"memory": "4g", "vcpus": 3, "disk_gb": 42})
        b = self.saved(name="同节点", runtime_type="docker")
        c = self.saved(name="另一节点", node_id="other-node")
        self.assertIs(a.installer, b.installer)
        self.assertIsNot(a.installer, c.installer)
        self.assertEqual(a.spec["id"], "slot5000")
        self.assertEqual(c.container.spec, {"memory": "3g", "vcpus": 2, "disk_gb": 12})
        restored = service.ClusterFleet(self.root).select("slot5000")
        self.assertEqual(restored.container.hardware, a.container.hardware)
        self.assertEqual(restored.container.volume, a.container.volume)
        for field in ("uuid", "serial", "mac"):
            self.assertNotEqual(
                a.container.hardware[field], c.container.hardware[field]
            )
        self.assertEqual(uuid.UUID(a.container.hardware["uuid"]).version, 4)
        self.assertEqual(int(a.container.hardware["mac"][:2], 16) & 3, 2)
        self.assertLessEqual(len(a.container.hardware["serial"]), 20)
        self.assertEqual(a.public()["node_id"], "node-a")
        self.assertEqual(a.public()["platform"], "kvm")
        self.assertFalse(a.public()["kvm_enabled"])
        self.assertNotIn("machine", b.public())
        self.assertNotIn("kvm_enabled", b.public())
        details = json.dumps(self.registry.public())
        for private in (a.spec["key"], a.container.tag, ENGINE, self.cfg["bridges"]):
            self.assertNotIn(private, details)

    def test_rejects_unregistered_fields_and_invalid_specs_before_connecting(self):
        attempts = (
            [
                {"node_id": value}
                for value in (
                    "",
                    None,
                    False,
                    "../host",
                    "x/y",
                    "tcp://x",
                    "x\n",
                    "x" * 65,
                )
            ]
            + [
                {"runtime_type": value}
                for value in (None, "vm", "Docker", "tcg", "--privileged")
            ]
            + [
                {"node_id": "local", "runtime_type": "docker"},
                {"runtime_type": "docker", "machine": {}},
                {"machine": None},
                {"machine": "invalid"},
                {"machine": {"serial": "override"}},
                {"machine": {"memory": "2g --privileged"}},
                {"machine": {"memory": []}},
            ]
        )
        for key in (
            "engine",
            "argv",
            "port",
            "volume",
            "image",
            "uuid",
            "placement",
            "host",
        ):
            attempts.append({key: "/run/docker.sock"})
        for key, invalid in (
            ("first", [True, 4999, 10000, 5000.0, "5000"]),
            ("vcpus", [True, 0, 17, 2.5, "2"]),
            ("disk_gb", [False, 7, 201, 20.0, "12"]),
        ):
            for value in invalid:
                args = {key: value}
                attempts.append(args if key == "first" else {"machine": args})
        with patch.object(ce.Engine, "identifier") as identify:
            for extra in attempts:
                with self.subTest(extra=extra):
                    self.invalid(400, self.registry.reserve_slot, {**REQUEST, **extra})
            with patch.object(Path, "is_char_device", return_value=False):
                self.invalid(
                    409, self.registry.reserve_slot, {**REQUEST, "node_id": "local"}
                )
            identify.assert_not_called()
            identify.side_effect = ce.EngineError("private diagnostic")
            self.invalid(503, self.registry.reserve_slot, REQUEST)
        self.assertFalse(self.registry.pending)

    def test_high_number_boundary_orphaned_guest_and_corrupt_placement(self):
        for identity in [
            "slot",
            "slot1",
            "slot4999",
            "slot05000",
            "slot10000",
            "slot5000/..",
            None,
        ]:
            self.assertFalse(ce.slot_id(identity))
        for identity in ["slot5000", "slot9999"]:
            self.assertTrue(ce.slot_id(identity))
        (self.root / "vm" / "slot5000").mkdir()
        self.assertEqual(self.reserve().spec["id"], "slot5001")
        last = self.reserve(name="尾号", first=9999)
        self.assertEqual(last.spec["id"], "slot9999")
        self.invalid(409, self.reserve, name="没有空位", first=9999)
        for extra in (
            {"id": "slot4999"},
            {"placement": {**last.spec["placement"], "command": "bash"}},
            {"placement": {**last.spec["placement"], "uuid": str(uuid.UUID(int=0))}},
        ):
            with self.assertRaises(ce.EngineError):
                ce.Guest(self.root, self.cfg, {**last.spec, **extra})

    def test_bridge_is_only_a_bound_local_socket(self):
        # A synthetic short absolute path avoids AF_UNIX path-length limits on macOS.
        base = Path("/synthetic-orbit-bridge")
        expected = base / "node-a" / "docker.sock"
        info = SimpleNamespace(st_mode=stat.S_IFSOCK | 0o600, st_uid=os.getuid())
        with patch.object(Path, "lstat", return_value=info):
            engine = ce.Engine({"bridges": str(base)}, "node-a")
            self.assertEqual(
                engine.cmd("info"),
                [ce.DOCKER, "--host", "unix://" + str(expected), "info"],
            )
            info.st_uid += 1
            with self.assertRaises(ce.EngineError):
                engine.cmd("info")
            info.st_uid -= 1
            info.st_mode = stat.S_IFREG | 0o600
            with self.assertRaises(ce.EngineError):
                engine.cmd("info")
        for node in ("../x", "node-a/docker.sock", "\n", "--arg=/tmp"):
            with self.assertRaises(ce.EngineError):
                ce.bridge(base, node)
        target = self.root / "real"
        target.mkdir()
        alias = self.root / "symlink"
        alias.symlink_to(target, target_is_directory=True)
        for bad in (
            alias,
            Path("relative"),
            self.root / "a,src=etc",
            self.root / "a" / "..",
        ):
            with self.assertRaises(ce.EngineError):
                ce.bridge(bad, "node-a")

    def test_untrusted_bridge_and_archive_configuration_are_rejected(self):
        source = self.root / "cluster.json"
        for invalid in (
            {"namespace": "../bad"},
            {"bridges": "relative"},
            {"images": None},
            {"images": {"docker": self.image}},
            {
                "images": {
                    **self.cfg["images"],
                    "kvm": {**self.image, "ids": ["latest"]},
                }
            },
            {
                "images": {
                    **self.cfg["images"],
                    "kvm": {**self.image, "archive": "/a/../image"},
                }
            },
        ):
            fleet.write_private(source, json.dumps({**self.cfg, **invalid}))
            with self.assertRaises(ValueError):
                service.configuration(self.root)
        source.chmod(0o644)
        self.invalid(500, service.configuration, self.root)

    def test_image_ids_match_exporter_and_runtime_limits(self):
        source = self.root / "cluster.json"
        for ids in (None, [], IMAGE, [IMAGE, None], [IMAGE] * 4):
            image = {**self.image, "ids": ids}
            config = {**self.cfg, "images": {"kvm": image, "docker": self.image}}
            fleet.write_private(source, json.dumps(config))
            with self.assertRaises(ValueError):
                service.configuration(self.root)
            with self.assertRaises(ce.EngineError):
                ce.Engine(self.cfg, "node-a").image(image, "kvm", lambda _: None)
        self.run.assert_not_called()

    def test_container_and_control_pipe_use_current_binding_after_rebind(self):
        for runtime in ("docker", "kvm"):
            machine = self.saved(name=runtime, runtime_type=runtime)
            identity = machine.spec["id"]
            for entry, url in [
                ("px-7", "http://192.0.2.1:8080"),
                ("px-7", "http://192.0.2.2:8080"),
                ("px-7", "socks5h://192.0.2.3:1080"),
                ("px-local", ""),
                (None, None),
            ]:
                with self.subTest(runtime=runtime, entry=entry, url=url):
                    self.registry.set_proxy(identity, entry, url)
                    with patch.object(fleet.Machine, "start"):
                        machine.start()
                    self.assertEqual(machine.container.proxy_url, url or None)
                    args = machine.container.run_args(IMAGE, "native")
                    env = dict(arg.split("=", 1) for arg in option(args, "--env"))
                    expected = url if url and url.startswith("http:") else None
                    self.assertEqual(env.get("HTTPS_PROXY"), expected)
                    self.assertEqual(fleet.runtime_proxy(machine.spec), url or None)

    def test_launch_options_are_private_and_constrained(self):
        for kind in ("kvm", "docker"):
            guest = self.reserve(name=kind, runtime_type=kind).container
            for mode in fleet.MODES:
                args = guest.run_args(IMAGE, mode)
                self.assertEqual(args[-2:], [IMAGE, mode])
                self.assertEqual(option(args, "--cap-drop"), ["ALL"])
                self.assertEqual(
                    option(args, "--security-opt"), ["no-new-privileges:true"]
                )
                self.assertEqual(
                    option(args, "--network"),
                    ["none" if mode == "demo" else guest.network],
                )
                self.assertIn("--read-only", args)
                self.assertIn("--pull=never", args)
                self.assertNotIn("--privileged", args)
                self.assertNotIn("--publish", args)
                self.assertNotIn("docker.sock", " ".join(args))
                target = "/vm" if kind == "kvm" else "/home/slot"
                self.assertEqual(
                    option(args, "--mount"),
                    [f"type=volume,source={guest.volume},target={target}"],
                )
                if kind == "kvm":
                    self.assertEqual(option(args, "--device"), ["/dev/kvm:/dev/kvm:rw"])
                    env = dict(arg.split("=", 1) for arg in option(args, "--env"))
                    for k, v in guest.hardware.items():
                        self.assertEqual(env["ORBIT_VM_" + k.upper()], v)
                    self.assertEqual(env["ORBIT_VM_RAM_MIB"], "3072")
                    self.assertEqual(env["ORBIT_VM_DISK_GB"], "12")
                    self.assertEqual(env["ORBIT_VM_CPUS"], "2")
                else:
                    self.assertEqual(option(args, "--user"), ["32271:32271"])
                    self.assertNotIn("--device", args)
                    self.assertNotIn("--env", args)
            for image, mode in [("mutable:latest", "demo"), (IMAGE, "sh")]:
                with self.assertRaises(ce.EngineError):
                    guest.run_args(image, mode)


class NodeIsolation(Case):
    def setUp(self):
        super().setUp()
        self.machine = self.saved()
        self.guest = self.machine.container
        self.engine = self.guest.engine
        self.read = self.enterContext(patch.object(self.engine, "read"))

    def test_host_must_be_linux_x64_and_pinned_even_after_image_load(self):
        for raw in (
            f"{ENGINE}|darwin|amd64",
            f"{ENGINE}|linux|arm64",
            "bad|linux|amd64",
        ):
            self.read.return_value = raw
            with self.assertRaises(ce.EngineError):
                self.engine.identifier()
        self.read.return_value = f"{FOREIGN}|linux|amd64"
        with self.assertRaises(ce.EngineError):
            self.guest.reap()
        with (
            patch.object(self.guest, "reap"),
            patch.object(self.engine, "image", return_value=IMAGE),
            patch.object(self.guest, "ensure_volume") as ensure_volume,
        ):
            self.read.side_effect = [
                f"{ENGINE}|linux|x86_64",
                f"{FOREIGN}|linux|x86_64",
            ]
            with self.assertRaises(ce.EngineError):
                self.guest.launch("native", lambda _: None, threading.Event())
            ensure_volume.assert_not_called()
        self.spawn.assert_not_called()

    def test_no_foreign_or_recycled_container_stop(self):
        g = self.guest
        own = f"/{g.name}|{g.tag}|{g.volume}"
        for bad in (
            "wrong",
            own.replace(g.volume, "another"),
            own.replace(g.tag, "foreign"),
        ):
            self.read.reset_mock()
            self.read.side_effect = [f"{ENGINE}|linux|amd64", CID, bad]
            with self.assertRaises(ce.EngineError):
                g.reap()
            self.assertNotIn(
                "stop", [call.args[0] for call in self.read.call_args_list]
            )
        self.read.reset_mock()
        self.read.side_effect = [f"{ENGINE}|linux|amd64", CID, own, "", ""]
        g.reap()
        stop = [
            call.args for call in self.read.call_args_list if call.args[0] == "stop"
        ]
        self.assertEqual(stop, [("stop", "--time", "62", CID)])

    def test_volume_cannot_be_recreated_reassigned_or_silently_adopted(self):
        g = self.guest
        own = "local|" + g.tag
        self.read.return_value = "local|foreign"
        with self.assertRaises(ce.EngineError):
            g.ensure_volume()
        self.assertFalse(g.stamp.exists())
        self.read.side_effect = [None, g.volume, own]
        g.ensure_volume()
        self.assertEqual(fleet.private_text(g.stamp), g.tag)
        for value in (None, "nfs|" + g.tag, "local|someone-else"):
            self.read.reset_mock()
            self.read.side_effect = [value]
            with self.assertRaises(ce.EngineError):
                g.ensure_volume()
            self.assertEqual(self.read.call_count, 1)
        fleet.write_private(g.stamp, "foreign")
        self.read.side_effect = [own]
        with self.assertRaises(ce.EngineError):
            g.ensure_volume()

    def test_preexisting_network_requires_private_bridge_and_matching_label(self):
        for value in (
            "host|false|x",
            "bridge|true|" + self.guest.network,
            "bridge|false|other",
        ):
            self.read.return_value = value
            with self.assertRaises(ce.EngineError):
                self.guest.ensure_network()
        self.read.side_effect = [None, "", "bridge|false|" + self.guest.network]
        self.guest.ensure_network()
        self.assertIn(
            "com.docker.network.bridge.enable_icc=false",
            self.read.call_args_list[-2].args,
        )

    def test_image_is_imported_only_once_after_digest_and_label_validation(self):
        self.read.side_effect = [None, None, OTHER + "|linux|amd64|1"]
        seen = []

        def load(args, **kwargs):
            self.assertEqual(args[-3:], ["image", "load", "--quiet"])
            self.assertEqual(kwargs["env"], ce.ENV)
            seen.append(kwargs["stdin"].read())
            return SimpleNamespace(returncode=0)

        self.run.side_effect = load
        with patch.object(ce, "bridge", return_value=Path("/fake/docker.sock")):
            self.assertEqual(
                self.engine.image(self.image, "kvm", lambda _: None), OTHER
            )
        self.assertEqual(seen, [self.archive.read_bytes()])
        self.assertIn("vm2api.terminal.kvm", self.read.call_args.args[-2])
        self.read.side_effect = [IMAGE + "|linux|amd64|1"]
        self.assertEqual(self.engine.image(self.image, "docker", lambda _: None), IMAGE)
        self.assertIn("vm2api.terminal.cluster", self.read.call_args.args[-2])
        self.run.assert_called_once()

    def test_invalid_images_never_load_or_pull_by_tag(self):
        for bad in (
            IMAGE,
            IMAGE + "|linux|amd64|1|extra",
            "xx|linux|amd64|1",
            IMAGE + "|linux|arm64|1",
            IMAGE + "|linux|amd64|0",
        ):
            self.read.return_value = bad
            with self.assertRaises(ce.EngineError):
                self.engine.image(self.image, "docker", lambda _: None)
        self.read.return_value = None
        for extra in ({"sha256": "0" * 64}, {"ids": ["mutable:latest"]}):
            with self.assertRaises(ce.EngineError):
                self.engine.image({**self.image, **extra}, "kvm", lambda _: None)
        self.archive.chmod(0o666)
        with self.assertRaises(ce.EngineError):
            self.engine.image(self.image, "kvm", lambda _: None)
        original = self.archive.with_suffix(".original")
        self.archive.rename(original)
        self.archive.symlink_to(original)
        with self.assertRaises(ce.EngineError):
            self.engine.image(self.image, "kvm", lambda _: None)
        self.run.assert_not_called()

    def test_import_success_does_not_bypass_image_identity(self):
        # An OCI index, platform manifest and config may all be valid IDs.
        index = "sha256:" + "f" * 64
        source = {**self.image, "ids": [IMAGE, index, OTHER]}
        self.read.side_effect = [None, index + "|linux|amd64|1"]
        self.assertEqual(self.engine.image(source, "kvm", lambda _: None), index)
        self.run.assert_not_called()
        self.read.side_effect = [
            None,
            None,
            None,
            "sha256:" + "d" * 64 + "|linux|amd64|1",
        ]
        self.run.side_effect = None
        self.run.return_value = SimpleNamespace(returncode=0)
        with (
            patch.object(ce, "bridge", return_value=Path("/fake/docker.sock")),
            self.assertRaises(ce.EngineError),
        ):
            self.engine.image(source, "kvm", lambda _: None)
        self.run.assert_called_once()
        self.spawn.assert_not_called()


class ControlPipe:
    """A managed child with real pipe readiness and EOF, never a CLI process."""

    def __init__(self, markers=1, *, acknowledge=True):
        read, write = os.pipe()
        self.stdout = os.fdopen(read, "rb", buffering=0)
        self.output = os.fdopen(write, "wb", buffering=0)
        self.output.write(
            b"@orbit:kvm-enabled\n" * markers
            + f"{fleet.CLI_VERSION} (Claude Code)\n@slot:verified {fleet.CLI_SHA}\n@slot:config\n".encode()
        )
        self.returncode = None
        self.stdin = Mock()
        self.stdin.close.side_effect = self.close

        def respond(data):
            if acknowledge:
                self.output.write(b"@slot:ready\n")
            else:
                self.output.close()
            return len(data)

        self.stdin.write.side_effect = respond

    def close(self):
        self.output.close()
        self.returncode = 0

    def wait(self, timeout):
        return self.returncode

    def poll(self):
        return self.returncode


class Attestation(Case):
    def setUp(self):
        super().setUp()
        self.machine = self.saved(mode="deepseek", upstream_key=UPSTREAM)
        self.guest = self.machine.container
        self.host = self.enterContext(
            patch.object(ce.Engine, "identifier", return_value=ENGINE)
        )
        self.enterContext(patch.object(ce.Guest, "current", return_value=CID))
        self.enterContext(
            patch.object(ce, "bridge", return_value=Path("/fake/docker.sock"))
        )
        self.read = self.enterContext(patch.object(ce.Engine, "read"))

    def check_refusal(self, markers, evidence):
        machine = self.machine
        proc = ControlPipe(markers, acknowledge=False)
        self.addCleanup(proc.close)
        self.addCleanup(proc.stdout.close)
        self.read.reset_mock()
        self.read.return_value = json.dumps(evidence)
        machine.enabled = False
        machine.state = "booting"
        box = [UPSTREAM]
        with patch.object(machine, "_launch", return_value=proc):
            machine._boot(box)
        proc.stdin.write.assert_not_called()
        self.assertEqual(box, [])
        self.assertEqual(machine.state, "error")
        self.assertFalse(machine.public()["kvm_enabled"])
        self.assertIsNone(self.guest.cid)
        self.assertNotIn(UPSTREAM, json.dumps(machine.public()))
        if self.guest.live.exists():
            self.assertNotIn(CID, fleet.private_text(self.guest.live))

    def test_missing_or_repeated_kvm_marker_never_receives_config(self):
        for count in (0, 2):
            with self.subTest(markers=count):
                self.check_refusal(count, proof(self.guest))
                self.read.assert_not_called()

    def test_false_incomplete_or_malformed_proofs_never_receive_config(self):
        evidence = proof(self.guest)
        invalid = [
            None,
            [],
            {},
            {"kvm": True},
            *[
                {**evidence, "qmp": qmp}
                for qmp in (
                    None,
                    [],
                    {},
                    {"present": True, "enabled": False},
                    {"present": False, "enabled": True},
                    {"present": True, "enabled": 1},
                )
            ],
            {**evidence, "kvm": False},
            {**evidence, "serial": "different"},
            {**evidence, "mac": "02:00:00:00:00:00"},
            {**evidence, "uuid": str(uuid.uuid4())},
            {**evidence, "boot_id": str(uuid.UUID(int=0))},
            {**evidence, "boot_id": 3},
            {k: v for k, v in evidence.items() if k != "serial"},
        ]
        for index, bad in enumerate(invalid):
            with self.subTest(index=index):
                self.check_refusal(1, bad)

    def test_wrong_daemon_blocks_publish_pty_and_new_relay(self):
        self.host.return_value = FOREIGN
        self.read.return_value = json.dumps(proof(self.guest))
        with patch.object(self.guest, "current") as current:
            with self.assertRaises(ce.EngineError):
                self.guest.publish()
            current.assert_not_called()
        self.read.assert_not_called()
        fleet.write_private(self.guest.live, json.dumps([self.guest.tag, CID]))
        with self.assertRaises(SystemExit):
            ce.attach(self.root, self.guest.slot)
        self.execve.assert_not_called()
        self.guest.cid = CID
        with self.assertRaises(ce.EngineError):
            ce.RelayHTTP(self.guest).connect()
        self.spawn.assert_not_called()

    def test_untrusted_verify_json_fails_before_publishing_any_identifier(self):
        good = json.dumps(proof(self.guest))
        for value in (
            "null",
            "not JSON",
            123,
            " " * 4096 + good,
            good.replace('"enabled": true', '"enabled": false, "enabled": true'),
            good.replace('"kvm": true', '"kvm": true, "value": NaN'),
            json.dumps({**proof(self.guest), "boot_id": "invalid"}),
        ):
            self.read.return_value = value
            with self.assertRaises(ce.EngineError):
                self.guest.publish()
            self.assertIsNone(self.guest.cid)
            self.assertFalse(self.guest.live.exists())

    def test_replaced_generation_cannot_win_a_slow_host_check(self):
        guest = self.guest
        guest.cid = CID
        fleet.write_private(guest.live, json.dumps([guest.tag, CID]))

        def replaced():
            guest.cid = "b" * 64
            fleet.write_private(guest.live, json.dumps([guest.tag, guest.cid]))
            return ENGINE

        self.host.side_effect = replaced
        relay = ce.RelayHTTP(guest)
        with self.assertRaises(ce.EngineError):
            relay.connect()
        self.spawn.assert_not_called()
        fleet.write_private(guest.live, json.dumps([guest.tag, CID]))
        with self.assertRaises(ce.EngineError):
            ce.live_guest(self.root, guest.slot)

    def test_late_cleanup_cannot_cancel_a_concurrent_retry(self):
        machine, guest = self.machine, self.guest
        newer = "b" * 64
        fleet.write_private(guest.live, json.dumps([guest.tag, CID]))
        restarting, published = threading.Event(), threading.Event()
        release = threading.Event()

        def base_boot(current, secrets):
            secrets.clear()
            if not restarting.is_set():
                with current.lock:
                    current.state = "error"
                restarting.set()
                published.wait(3)
            else:
                guest.cid = newer
                fleet.write_private(guest.live, json.dumps([guest.tag, newer]))
                published.set()
                release.wait(3)

        with patch.object(fleet.Machine, "_boot", autospec=True, side_effect=base_boot):
            machine.start(UPSTREAM)
            old = machine.thread
            try:
                self.assertTrue(restarting.wait(2))
                self.assertEqual(fleet.private_text(guest.live), "")
                machine.start(UPSTREAM)
                self.assertTrue(published.wait(2))
                old.join(2)
                self.assertFalse(old.is_alive())
                self.assertEqual(guest.cid, newer)
                self.assertEqual(
                    json.loads(fleet.private_text(guest.live)), [guest.tag, newer]
                )
            finally:
                release.set()
                published.set()
                old.join(2)
                machine.thread.join(2)
        self.assertIsNone(guest.cid)
        self.assertEqual(fleet.private_text(guest.live), "")

    def test_pty_is_scoped_to_registered_generation_and_lease(self):
        guest = self.guest
        pid = 2771
        lease_file = guest.folder / f"pty-{pid}"
        with patch.object(os, "getppid", return_value=pid):
            for tag, cid in (("wrong", CID), (guest.tag, "f" * 64)):
                fleet.write_private(guest.live, json.dumps([tag, cid]))
                with self.assertRaises(SystemExit):
                    ce.attach(self.root, guest.slot)
            self.execve.assert_not_called()
            self.assertFalse(lease_file.exists())
            fleet.write_private(guest.live, json.dumps([guest.tag, CID]))
            ce.attach(self.root, guest.slot)
        self.execve.assert_called_once()
        _, args, env = self.execve.call_args.args
        self.assertEqual(env, ce.ENV)
        identity, cid, lease = json.loads(fleet.private_text(lease_file))
        self.assertEqual((identity, cid), (guest.slot, CID))
        self.assertRegex(lease, "^[0-9a-f]{32}$")
        self.assertEqual(
            args[-7:],
            ["exec", "-it", "-e", "ORBIT_PTY_LEASE=" + lease, CID, ce.BINARY, "attach"],
        )
        ce.release_pty(self.root, guest.slot, pid)
        self.read.assert_called_once_with(
            "exec",
            "-e",
            "ORBIT_PTY_LEASE=" + lease,
            CID,
            ce.BINARY,
            "detach",
            timeout=10,
        )
        self.assertFalse(lease_file.exists())
        fleet.write_private(lease_file, json.dumps([guest.slot, "f" * 64, lease]))
        ce.release_pty(self.root, guest.slot, pid)
        self.read.assert_called_once()


class ColdRelayChecks(Case):
    """Hold Docker info in flight until every other cold socket has joined."""

    def setUp(self):
        super().setUp()
        self.guest = self.saved().container
        self.guest.cid = CID
        self.host = self.enterContext(
            patch.object(ce.Engine, "identifier", return_value=ENGINE)
        )
        self.enterContext(
            patch.object(ce, "bridge", return_value=Path("/fake/docker.sock"))
        )
        self.spawn.side_effect = None
        self.spawn.return_value = SimpleNamespace(wait=lambda timeout: 0)
        self.workers = self.enterContext(ThreadPoolExecutor(max_workers=8))

    def connection(self, guest):
        conn = ce.RelayHTTP(guest)
        self.addCleanup(conn.close)
        return conn

    def blocked(self, result=ENGINE):
        entered, release = threading.Event(), threading.Event()
        joined = threading.Barrier(4, timeout=3)
        connections = [self.connection(self.guest) for _ in range(4)]
        self.addCleanup(release.set)

        def probe():
            entered.set()
            self.assertTrue(release.wait(timeout=5))
            if isinstance(result, BaseException):
                raise result
            return result

        with patch.object(self.guest.engine, "identifier", side_effect=probe) as host:
            jobs = [self.workers.submit(connections[0].connect)]
            self.assertTrue(entered.wait(timeout=3))
            check = self.guest._relay_check[1]
            wait = check.result

            def follower(timeout):
                self.assertEqual(timeout, 22)
                joined.wait()
                return wait(timeout)

            with patch.object(check, "result", side_effect=follower):
                jobs.extend(self.workers.submit(c.connect) for c in connections[1:])
                joined.wait()
            host.assert_called_once_with()
        return release, jobs, connections

    def test_four_relays_share_only_the_inflight_check_and_never_the_socket(self):
        release, jobs, connections = self.blocked()
        self.spawn.assert_not_called()
        release.set()
        for job in jobs:
            job.result(timeout=3)
        self.assertEqual(len({c.sock.fileno() for c in connections}), 4)
        self.assertTrue(all(c.sock.gettimeout() == 35 for c in connections))
        self.assertEqual(self.spawn.call_count, 4)
        self.assertIsNone(self.guest._relay_check)
        self.connection(self.guest).connect()
        self.host.assert_called_once_with()
        self.assertEqual(self.spawn.call_count, 5)

    def test_shared_refusal_or_error_cannot_launch_or_poison_the_next_probe(self):
        for failure, leader_error in (
            (FOREIGN, ce.EngineError),
            (subprocess.TimeoutExpired("info", 22), subprocess.TimeoutExpired),
        ):
            with self.subTest(failure=failure):
                self.spawn.reset_mock()
                self.host.reset_mock()
                release, jobs, _ = self.blocked(failure)
                release.set()
                for i, job in enumerate(jobs):
                    with self.assertRaises(leader_error if i == 0 else ce.EngineError):
                        job.result(timeout=3)
                self.spawn.assert_not_called()
                self.assertIsNone(self.guest._relay_check)
                self.connection(self.guest).connect()
                self.host.assert_called_once_with()
                self.assertEqual(self.spawn.call_count, 1)

    def test_other_guest_with_identical_engine_and_cid_checks_independently(self):
        other = self.saved(name="other").container
        other.cid = CID
        release, jobs, _ = self.blocked(FOREIGN)
        self.connection(other).connect()
        self.host.assert_called_once_with()
        release.set()
        for job in jobs:
            with self.assertRaises(ce.EngineError):
                job.result(timeout=3)
        self.assertEqual(self.spawn.call_count, 1)

    def test_old_probe_cannot_authorize_or_clear_a_new_publication(self):
        guest = self.guest
        old = ce.RelayPool(guest, SimpleNamespace(poll=lambda: None), 1)
        self.addCleanup(old.close)
        release, stale, _ = self.blocked()
        guest.unpublish()
        with (
            patch.object(guest, "current", return_value=CID),
            patch.object(guest.engine, "read", return_value=json.dumps(proof(guest))),
        ):
            guest.publish()  # Even reusing the same CID requires a fresh probe.
        self.host.assert_called_once_with()
        resume, current, _ = self.blocked()
        newer = guest._relay_check
        release.set()
        for job in stale:
            with self.assertRaises(ce.EngineError):
                job.result(timeout=3)
        self.assertIs(guest._relay_check, newer)
        with self.assertRaises(http.client.NotConnected):
            old._borrow()
        self.spawn.assert_not_called()
        resume.set()
        for job in current:
            job.result(timeout=3)
        self.assertEqual(self.spawn.call_count, 4)

    def test_replaced_engine_or_container_invalidates_every_waiter(self):
        guest = self.guest
        for field, value in (
            ("cid", "d" * 64),
            ("engine", ce.Engine(self.cfg, guest.node)),
            ("engine_id", FOREIGN),
        ):
            with self.subTest(field=field):
                release, jobs, _ = self.blocked()
                with patch.object(guest, field, value):
                    release.set()
                    for job in jobs:
                        with self.assertRaises(ce.EngineError):
                            job.result(timeout=3)
                self.spawn.assert_not_called()

    def test_follower_timeout_does_not_cancel_the_probe_or_retry(self):
        release, jobs, _ = self.blocked()
        with patch.object(ce, "ENGINE_READ_SECONDS", 0):
            with self.assertRaises(TimeoutError):
                self.connection(self.guest).connect()
        self.host.assert_not_called()
        self.spawn.assert_not_called()
        release.set()
        for job in jobs:
            job.result(timeout=3)
        self.assertEqual(self.spawn.call_count, 4)

    def test_unpublish_during_exec_reaps_the_child_before_any_request(self):
        proc = Mock()

        def replaced(*args, **kwargs):
            self.guest.unpublish()
            return proc

        self.spawn.side_effect = replaced
        conn = self.connection(self.guest)
        with self.assertRaises(ce.EngineError):
            conn.connect()
        self.assertIsNone(conn.sock)
        self.assertIsNone(conn.proc)
        proc.wait.assert_called_once_with(timeout=0.35)
        self.assertEqual(self.spawn.call_count, 1)


class RelayReuse(Case):
    """Real HTTP framing over socketpairs, with synthetic cold relay latency."""

    ACK = b"Keep-Alive: timeout=135\r\n"
    LONG_ACK = b"Keep-Alive: timeout=615\r\n"

    def setUp(self):
        super().setUp()
        self.now = 0
        self.methods = []
        self.negotiations = []
        self.extended = []
        self.timeouts = []
        self.reply_headers = b""
        self.status = 200
        clock = SimpleNamespace(monotonic=lambda: self.now)
        self.enterContext(patch.object(ce.guest_http, "time", clock))
        self.timer = self.enterContext(patch.object(ce.guest_http.threading, "Timer"))
        self.timer.side_effect = lambda delay, fn, args: Mock(fire=lambda: fn(*args))
        self.enterContext(
            patch.object(ce, "bridge", return_value=Path("/fake/docker.sock"))
        )
        self.host = self.enterContext(
            patch.object(ce.Engine, "identifier", side_effect=self.identify)
        )
        self.spawn.side_effect = self.relay
        self.enterContext(
            patch.object(
                ce.RelayHTTP, "getresponse", autospec=True, side_effect=self.reply
            )
        )

    def pool(self, runtime="kvm", *, parallel=False):
        name = f"{runtime}-{len(self.registry.machines)}"
        guest = self.saved(name=name, runtime_type=runtime).container
        guest.cid = CID
        pool = ce.RelayPool(
            guest, SimpleNamespace(poll=lambda: None), 1, parallel=parallel
        )
        self.addCleanup(pool.close)
        return pool

    def identify(self):
        self.now += 0.7
        return ENGINE

    def relay(self, args, *, stdin, stdout, **kwargs):
        self.assertEqual(args[-5:], ["exec", "-i", CID, ce.BINARY, "relay"])
        self.assertIs(stdin, stdout)
        self.now += 1
        peer = stdin.dup()
        peer.settimeout(2)
        self.addCleanup(peer.close)
        return SimpleNamespace(peer=peer, wait=lambda timeout: peer.close())

    def reply(self, conn):
        peer = conn.proc.peer
        with peer.makefile("rb") as src:
            method, path, _ = src.readline().split()
            headers = http.client.parse_headers(src)
            src.read(int(headers.get("Content-Length", 0)))
        self.methods.append(method)
        self.negotiations.append(headers.get_all("X-Orbit-Keepalive", []))
        self.extended.append(headers.get_all("X-Orbit-Relay-Idle", []))
        self.timeouts.append(conn.sock.gettimeout())
        if self.status is None:
            raise TimeoutError("synthetic timeout after dispatch")
        head = f"HTTP/1.1 {self.status} QA\r\n".encode() + self.reply_headers
        if method == b"POST":
            peer.sendall(
                head + b"Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n"
            )
        else:
            body = b'{"data":[{"id":"sonnet"}]}' if path == b"/v1/models" else b"{}"
            peer.sendall(head + f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        return http.client.HTTPConnection.getresponse(conn)

    def request(self, pool, method="POST", **options):
        path = "/v1/messages" if method == "POST" else "/v1/usage"
        body = b"{}" if method == "POST" else None
        with pool.response(method, path, body, {}, **options) as r:
            self.assertEqual(r.read1(65536), b"{}")
            self.assertEqual(r.read1(65536), b"")

    def advance(self, pool, seconds):
        until = self.now + seconds
        while pool._timer and pool._timer_due <= until:
            self.now = max(self.now, pool._timer_due)
            pool._timer.fire()
            if pool._timer:
                self.assertGreater(pool._timer_due, self.now)
        self.now = until

    RECEIPT = "/v1/usage?request_id=req_" + "a" * 32 + "&limit=1"

    def read_control(self, reply, path):
        expected = b'{"data":[{"id":"sonnet"}]}' if path == "/v1/models" else b"{}"
        self.assertEqual(reply.read(), expected)

    def startup(self, pool, *, ack=None):
        self.reply_headers = self.LONG_ACK if ack is None else ack
        with pool.response("GET", "/v1/models", None, {}) as reply:
            self.read_control(reply, "/v1/models")
        return reply

    def prime(self, pool, reply):
        workers = []
        thread = threading.Thread

        def capture(**kwargs):
            item = thread(**kwargs)
            workers.append(item)
            return item

        with patch.object(ce.threading, "Thread", side_effect=capture):
            pool.prime(reply, ADMIN, threading.Event())
        for item in workers:
            item.join(timeout=3)
            self.assertFalse(item.is_alive())
        return len(workers)

    def burst(self, pool):
        with contextlib.ExitStack() as group:
            replies = [
                group.enter_context(pool.response("POST", "/v1/messages", b"{}", {}))
                for _ in range(4)
            ]
            self.assertEqual(len({id(r) for r in replies}), 4)
            for r in replies:
                self.assertEqual(r.read(), b"{}")

    def test_four_verified_relays_span_idle_intervals_without_heartbeats(self):
        pool = self.pool(parallel=True)
        reply = self.startup(pool)
        self.assertEqual(self.prime(pool, reply), 3)
        self.assertEqual(self.methods, [b"GET"] * 4)
        self.assertEqual(len({id(c) for _, c, _ in pool._idle}), 4)
        for delay in (0, 11, 60, 119):
            self.advance(pool, delay)
            self.burst(pool)
            self.assertEqual(self.spawn.call_count, 4)
        self.advance(pool, 121)
        self.assertEqual(len(pool._idle), 1)
        self.assertEqual(self.prime(pool, reply), 0)
        self.advance(pool, 480)
        self.assertFalse(pool._idle)
        self.assertEqual(self.methods, [b"GET"] * 4 + [b"POST"] * 16)

    def test_prime_requires_opt_in_kvm_and_unambiguous_offer(self):
        for runtime, enabled, ack in (
            ("kvm", False, self.LONG_ACK),
            ("docker", True, self.LONG_ACK),
            ("kvm", True, self.ACK),
            ("kvm", True, self.LONG_ACK * 2),
            ("kvm", True, b""),
        ):
            with self.subTest(runtime=runtime, flag=enabled, ack=ack):
                pool = self.pool(runtime, parallel=enabled)
                reply = self.startup(pool, ack=ack)
                self.assertEqual(self.prime(pool, reply), 0)
                self.burst(pool)
                self.advance(pool, 11)
                self.assertLessEqual(len(pool._idle), 1)
                pool.close()

    def test_sibling_sheds_spares_even_with_a_borrower(self):
        for kind in ("docker", "kvm"):
            pool = self.pool(parallel=True)
            self.assertEqual(self.prime(pool, self.startup(pool)), 3)
            with pool.response("POST", "/v1/messages", b"{}", {}) as r:
                other = self.pool(kind, parallel=True)
                self.assertEqual(len(pool._idle), 1)
                self.assertEqual(self.prime(other, self.startup(other)), 0)
                self.assertEqual(r.read(), b"{}")
            self.advance(pool, 11)
            self.assertEqual(len(pool._idle), 1)
            self.burst(pool)
            self.advance(pool, 11)
            self.assertEqual(len(pool._idle), 1)
            other.close()
            self.burst(pool)
            self.advance(pool, 11)
            self.assertEqual(len(pool._idle), 4)
            pool.close()

    def test_new_short_error_expires_before_an_older_confirmed_spare(self):
        pool = self.pool(parallel=True)
        self.assertEqual(self.prime(pool, self.startup(pool)), 3)
        self.status = 400
        self.request(pool)
        self.advance(pool, 11)
        self.assertEqual(len(pool._idle), 3)
        self.advance(pool, 110)
        self.assertFalse(pool._idle)

    def test_spare_failure_never_retries_or_discards_the_startup_relay(self):
        pool = self.pool(parallel=True)
        reply = self.startup(pool)
        self.status = None
        self.assertEqual(self.prime(pool, reply), 3)
        self.assertEqual(len(pool._idle), 1)
        self.assertEqual(self.methods, [b"GET"] * 4)
        self.status = 200
        self.request(pool)
        self.assertEqual(self.spawn.call_count, 4)
        self.assertEqual(self.methods.count(b"POST"), 1)

    def test_first_burst_claims_connecting_spares_without_a_second_cold_dial(self):
        pool = self.pool(parallel=True)
        reply = self.startup(pool)
        starting, release, waiting = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        wait_for = pool._available.wait_for

        def blocked():
            starting.set()
            if not release.wait(4):
                raise TimeoutError
            return ENGINE

        callers = set()

        def blocked_call(predicate, timeout):
            callers.add(threading.get_ident())
            if len(callers) == 3:
                waiting.set()
            return wait_for(predicate, timeout=timeout)

        self.host.side_effect = blocked
        with (
            ThreadPoolExecutor(4) as jobs,
            patch.object(pool._available, "wait_for", blocked_call),
        ):
            pool.prime(reply, ADMIN, threading.Event())
            self.assertTrue(starting.wait(2))
            with pool.response("POST", "/v1/messages", b"{}", {}) as current:
                requests = [jobs.submit(self.request, pool) for _ in range(3)]
                try:
                    self.assertTrue(waiting.wait(2))
                    self.assertEqual(self.spawn.call_count, 1)
                finally:
                    release.set()
                for job in requests:
                    job.result(timeout=3)
                self.assertEqual(current.read(), b"{}")
            with pool._available:
                self.assertTrue(wait_for(lambda: not pool._preparing, timeout=3))
        self.assertEqual(self.spawn.call_count, 4)
        self.assertEqual(self.methods.count(b"GET"), 4)
        self.assertEqual(self.methods.count(b"POST"), 4)

    def test_abandoned_warmup_cannot_start_exec_after_slow_host_check(self):
        pool = self.pool(parallel=True)
        reply = self.startup(pool)
        starting, release = threading.Event(), threading.Event()

        def blocked():
            starting.set()
            if not release.wait(4):
                raise TimeoutError
            return ENGINE

        self.host.side_effect = blocked
        pool.prime(reply, ADMIN, threading.Event())
        try:
            self.assertTrue(starting.wait(2))
            with pool.response("POST", "/v1/messages", b"{}", {}) as current:
                with patch.object(pool._available, "wait_for", return_value=False):
                    cold = pool._borrow(inference=True)
                self.assertIsNone(cold.sock)
                cold.close()
                self.assertEqual(current.read(), b"{}")
        finally:
            release.set()
        with pool._available:
            self.assertTrue(
                pool._available.wait_for(lambda: not pool._preparing, timeout=3)
            )
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(self.methods, [b"GET", b"POST"])

    def test_thread_creation_failure_preserves_verified_channel(self):
        pool = self.pool(parallel=True)
        reply = self.startup(pool)
        with patch.object(ce.threading.Thread, "start", side_effect=RuntimeError):
            pool.prime(reply, ADMIN, threading.Event())
        self.assertFalse(pool._preparing)
        self.request(pool)
        self.assertEqual(self.spawn.call_count, 1)

    def test_timeout_drains_already_sent_gets_before_replacement(self):
        pool = self.pool(parallel=True)
        reply = self.startup(pool)
        sent = threading.Barrier(4)
        peers = []

        def delayed(conn):
            peer = conn.proc.peer
            with peer.makefile("rb") as src:
                if src.readline().split()[:2] != [b"GET", b"/v1/models"]:
                    raise AssertionError("not a warmup")
                http.client.parse_headers(src)
            peers.append(peer)
            sent.wait(3)
            # The request crossed the socket but there will be no reply.
            return http.client.HTTPConnection.getresponse(conn)

        wait_for = pool._available.wait_for

        def expire(predicate, timeout):
            return False if timeout == 4 else wait_for(predicate, timeout=timeout)

        with patch.object(ce.RelayHTTP, "getresponse", new=delayed):
            pool.prime(reply, ADMIN, threading.Event())
            sent.wait(3)
        self.assertEqual(len(pool._opening), 3)
        with pool.response("POST", "/v1/messages", b"{}", {}) as active:
            with patch.object(pool._available, "wait_for", side_effect=expire):
                cold = pool._borrow(inference=True)
            self.assertTrue(pool._abandon_prewarm)
            self.assertFalse(pool._opening)
            self.assertTrue(all(peer.fileno() == -1 for peer in peers))
            self.assertEqual(active.read(), b"{}")
            self.assertIsNone(cold.sock)
            cold.close()
        with pool._available:
            self.assertTrue(wait_for(lambda: not pool._preparing, timeout=3))
        self.assertEqual(self.spawn.call_count, 4)
        self.assertEqual(self.methods, [b"GET", b"POST"])
        self.request(pool)
        self.assertEqual(self.spawn.call_count, 4)

    def test_spare_launch_cannot_hold_ready_or_use_a_retired_generation(self):
        for action in ("stop", "close", "replace"):
            with self.subTest(action=action):
                pool = self.pool(parallel=True)
                reply = self.startup(pool)
                count = len(self.methods)
                stopping, release = threading.Event(), threading.Event()
                threads = []
                real = threading.Thread

                def launch(**kw):
                    thread = real(**kw)
                    threads.append(thread)
                    return thread

                def wait():
                    if not release.wait(4):
                        raise TimeoutError
                    return ENGINE

                self.host.side_effect = wait
                try:
                    with patch.object(ce.threading, "Thread", side_effect=launch):
                        pool.prime(reply, ADMIN, stopping)
                    self.assertEqual(len(threads), 3)
                    self.assertTrue(all(t.is_alive() for t in threads))
                    if action == "stop":
                        stopping.set()
                    elif action == "close":
                        pool.close()
                    else:
                        pool.guest._set_cid("a" * 64)
                finally:
                    release.set()
                    for thread in threads:
                        thread.join(timeout=3)
                        self.assertFalse(thread.is_alive())
                    self.host.side_effect = self.identify
                    pool.close()
                self.assertEqual(len(self.methods), count)

    def test_hot_receipt_can_give_its_relay_back_to_a_tool_result(self):
        for target, action in (
            (self.RECEIPT, "complete"),
            (self.RECEIPT, "abandon"),
            (self.RECEIPT, "close"),
            ("/v1/overview?limit=0&since_ms=1798387200000", "complete"),
            ("/v1/overview?limit=0", "abandon"),
            ("/v1/models", "complete"),
            ("/v1/telemetry", "close"),
            ("/v1/quota", "complete"),
        ):
            with (
                self.subTest(target=target, action=action),
                ThreadPoolExecutor(1) as executor,
            ):
                pool = self.pool()
                wait_for = pool._available.wait_for
                entered = threading.Event()

                def waiting(condition, timeout):
                    self.assertEqual(timeout, 0.2)
                    entered.set()
                    # A generous test deadline keeps the handshake deterministic.
                    return wait_for(condition, timeout=3)

                count = self.host.call_count
                self.request(pool)
                with (
                    patch.object(pool._available, "wait_for", waiting),
                    pool.response("GET", target, None, {}) as reply,
                ):
                    future = executor.submit(self.request, pool)
                    self.assertTrue(entered.wait(timeout=2))
                    if action == "close":
                        pool.close()
                        with self.assertRaises(http.client.NotConnected):
                            future.result(timeout=1)
                    if action != "abandon":
                        self.read_control(reply, target)
                if action != "close":
                    future.result(timeout=1)
                self.assertEqual(
                    self.host.call_count - count, 2 if action == "abandon" else 1
                )
                self.assertEqual(pool._hot_reads, 0)
                self.assertFalse(pool._waiting)

    def test_hot_receipt_timeout_falls_back_once_without_replaying_post(self):
        pool = self.pool()
        self.request(pool)
        with (
            pool.response("GET", self.RECEIPT, None, {}) as reply,
            patch.object(pool._available, "wait_for", return_value=False) as wait,
        ):
            self.request(pool)
            wait.assert_called_once()
            self.assertEqual(wait.call_args.kwargs["timeout"], 0.2)
            self.assertEqual(reply.read(), b"{}")
        self.assertEqual(self.host.call_count, 2)
        self.assertEqual(self.methods, [b"POST", b"GET", b"POST"])

    def test_only_a_warm_kvm_short_read_can_delay_a_post(self):
        for runtime, warm, path in (
            ("docker", True, self.RECEIPT),
            ("kvm", False, self.RECEIPT),
            ("kvm", True, "/v1/usage"),
            ("kvm", True, self.RECEIPT + "&other=1"),
            ("kvm", True, "/v1/messages"),
            ("docker", True, "/v1/models"),
            ("kvm", False, "/v1/overview?limit=0&since_ms=1"),
            ("kvm", True, "/v1/overview?limit=1&since_ms=1"),
            ("kvm", True, "/v1/overview?limit=0&since_ms=-1"),
            ("kvm", True, "/v1/overview?limit=0&since_ms=0&x=1"),
            ("kvm", True, "/v1/overview?limit=0&since_ms=" + "1" * 17),
            ("kvm", True, "/v1/models?after_id=sonnet"),
            ("kvm", True, "/v1/login"),
            ("kvm", True, "/v1/quota"),
            ("kvm", True, "/v1/telemetry"),
        ):
            with self.subTest(runtime=runtime, warm=warm, path=path):
                pool = self.pool(runtime)
                if warm:
                    self.request(pool)
                method = (
                    "POST"
                    if path in ("/v1/messages", "/v1/quota", "/v1/telemetry")
                    else "GET"
                )
                with (
                    pool.response(method, path, None, {}) as reply,
                    patch.object(pool._available, "wait_for") as wait,
                ):
                    self.request(pool)
                    wait.assert_not_called()
                    self.read_control(reply, path)

    def test_kvm_probe_stream_and_usage_negotiate_on_each_lease(self):
        machine = self.saved()
        machine.process = SimpleNamespace(poll=lambda: None)
        machine.container.cid = CID
        self.reply_headers = self.ACK
        pool = machine._connected()
        self.addCleanup(pool.close)
        self.assertTrue(machine.connected_once)
        self.advance(pool, 35)
        self.request(pool, control_timeout=35)
        self.advance(pool, 90)
        self.request(pool, "GET")
        self.assertEqual(self.host.call_count, 1)
        self.assertEqual(
            self.timeouts,
            [35, ce.guest_http.RESPONSE_SECONDS, ce.guest_http.CONTROL_SECONDS],
        )
        self.advance(pool, 119)
        self.assertEqual(len(pool._idle), 1)
        self.advance(pool, 2)
        self.assertFalse(pool._idle)
        self.request(pool)
        self.assertEqual(self.host.call_count, 2)
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(self.negotiations, [["120"]] * 4)
        self.assertEqual(self.methods, [b"GET", b"POST", b"GET", b"POST"])

    def test_kvm_idle_extension_needs_both_peers_and_never_replays(self):
        pool = self.pool()
        self.reply_headers = self.LONG_ACK
        self.request(pool)
        self.assertEqual(self.extended, [["600"]])
        self.assertEqual(self.negotiations, [["120"]])
        self.advance(pool, 599)
        self.assertEqual(self.methods, [b"POST"])
        self.request(pool, "GET")
        self.assertEqual(self.host.call_count, 1)
        self.advance(pool, 599)
        self.assertEqual(len(pool._idle), 1)
        self.advance(pool, 1)
        self.assertFalse(pool._idle)
        self.request(pool)
        self.assertEqual(self.host.call_count, 2)
        self.advance(pool, 300)
        self.status = None
        with self.assertRaises(TimeoutError):
            self.request(pool)
        self.assertFalse(pool._idle)
        self.assertEqual(self.methods, [b"POST", b"GET", b"POST", b"POST"])
        self.assertEqual(self.host.call_count, 2)

    def test_kvm_extended_idle_keeps_only_one_generation_checked_socket(self):
        pool = self.pool()
        self.reply_headers = self.LONG_ACK
        with pool.response("POST", "/v1/messages", b"{}", {}) as stream:
            self.request(pool, "GET")
            older = pool._idle[0][1]
            self.assertEqual(stream.read(), b"{}")
        self.advance(pool, 11)
        self.assertIsNone(older.sock)
        self.advance(pool, 290)
        self.assertEqual(len(pool._idle), 1)
        stale = pool._idle[0][1]
        stale.proc.peer.close()
        self.request(pool)
        self.assertIsNone(stale.sock)
        self.advance(pool, 290)
        pool.guest.cid = "b" * 64
        with self.assertRaises(http.client.NotConnected):
            self.request(pool)
        self.assertEqual(self.methods, [b"POST", b"GET", b"POST"])
        self.assertEqual(self.spawn.call_count, 3)
        self.assertFalse(pool._idle)

    def test_only_one_extended_channel_per_remote_node(self):
        first, second, other = self.pool(), self.pool(), self.pool()
        self.assertEqual(first.guest.node, second.guest.node)
        other.guest.node = "node-b"
        self.reply_headers = self.LONG_ACK
        self.request(first)
        self.request(second)
        self.request(other)
        self.advance(first, 156)
        self.advance(second, 0)
        self.advance(other, 0)
        self.assertEqual(len(first._idle), 1)
        self.assertFalse(second._idle)
        self.assertEqual(len(other._idle), 1)
        # A closed socket must give the extension back even if still referenced.
        retired = first._idle[0][1]
        first.close()
        self.assertIsNone(retired.sock)
        self.request(second)
        self.advance(second, 156)
        self.assertEqual(len(second._idle), 1)
        self.assertEqual(self.host.call_count, 4)

    def test_replacing_then_losing_the_newest_relay_cannot_revive_an_old_lease(self):
        first, second = self.pool(), self.pool()
        self.reply_headers = self.LONG_ACK
        with first.response("POST", "/v1/messages", b"{}", {}) as active:
            self.request(first, "GET")
            older = first._idle[-1][1]
            self.assertEqual(active.read(), b"{}")
        self.assertEqual(len(first._idle), 2)
        self.status = None
        with self.assertRaises(TimeoutError):
            self.request(first)
        self.assertIs(first._idle[0][1], older)
        self.status = 200
        self.request(second)
        self.advance(first, 11)
        self.assertIsNone(older.sock)
        self.assertFalse(first._idle)
        self.advance(second, 150)
        self.assertEqual(len(second._idle), 1)
        self.assertEqual(self.host.call_count, 3)
        self.assertEqual(self.methods, [b"POST", b"GET", b"POST", b"POST"])

    def test_only_the_current_successful_exact_ack_can_extend_kvm_idle(self):
        pool = self.pool()
        for headers, status in (
            (b"", 200),
            (self.ACK * 2, 200),
            (b"Keep-Alive: timeout=135, max=1\r\n", 200),
            (b"Keep-Alive: timeout=134\r\n", 200),
            (self.ACK, 400),
            (self.LONG_ACK, 400),
            (self.LONG_ACK + self.ACK, 200),
            (self.LONG_ACK * 2, 200),
            (b"Keep-Alive: timeout=614\r\n", 200),
        ):
            with self.subTest(headers=headers, status=status):
                self.reply_headers, self.status = self.ACK, 200
                self.request(pool)
                self.advance(pool, 35)
                earlier = pool._idle[0][1]
                self.reply_headers, self.status = headers, status
                self.request(pool, "GET")
                self.advance(pool, 19)
                self.assertIs(pool._idle[0][1], earlier)
                self.advance(pool, 2)
                self.assertFalse(pool._idle)
        docker = self.pool("docker")
        self.reply_headers, self.status = self.ACK, 200
        self.request(docker)
        self.assertEqual(self.negotiations[-1], [])
        self.assertEqual(self.extended[-1], [])
        self.advance(docker, 11)
        self.assertFalse(docker._idle)

    def test_earlier_expiry_wins_even_if_cancelled_timer_already_started(self):
        pool = self.pool()
        self.reply_headers = self.ACK
        with pool.response("POST", "/v1/messages", b"{}", {}) as stream:
            self.request(pool, "GET")
            self.advance(pool, 35)
            late = pool._timer
            self.request(pool, "GET")
            older = pool._idle[0][1]
            self.assertEqual(stream.read(), b"{}")
        late.cancel.assert_called_once()
        replacement = pool._timer
        late.fire()
        self.assertIs(pool._timer, replacement)
        self.assertEqual(len(pool._idle), 2)
        self.advance(pool, 11)
        self.assertIsNone(older.sock)
        self.assertEqual(len(pool._idle), 1)
        self.advance(pool, 90)
        timer = pool._timer
        pool.close()
        timer.fire()
        self.assertIsNone(pool._timer)
        self.assertFalse(pool._idle)
        with self.assertRaises(http.client.NotConnected):
            self.request(pool)
        self.assertEqual(self.methods, [b"POST", b"GET", b"GET"])

    def test_long_idle_connection_with_peer_eof_is_never_sent_another_post(self):
        pool = self.pool()
        self.reply_headers = self.ACK
        self.request(pool)
        self.advance(pool, 90)
        idle = pool._idle[0][1]
        idle.proc.peer.close()
        self.request(pool)
        self.assertIsNone(idle.sock)
        self.assertEqual(self.host.call_count, 2)
        self.assertEqual(self.methods, [b"POST", b"POST"])

    def test_long_idle_post_timeout_is_not_replayed(self):
        pool = self.pool()
        self.reply_headers = self.ACK
        self.request(pool, "GET")
        self.advance(pool, 90)
        self.status = None
        with self.assertRaises(TimeoutError):
            self.request(pool)
        self.assertFalse(pool._idle)
        self.assertEqual(self.methods, [b"GET", b"POST"])
        self.assertEqual(self.host.call_count, 1)

    def test_only_kvm_avoids_another_cold_relay_after_fifteen_seconds(self):
        for runtime, cold in (("docker", True), ("kvm", False)):
            with self.subTest(runtime=runtime):
                pool = self.pool(runtime)
                self.host.reset_mock()
                self.spawn.reset_mock()
                self.methods.clear()
                self.negotiations.clear()
                self.request(pool)
                self.request(pool, "GET")
                self.now += 10
                pool._timer.fire()
                self.now += 5
                start = self.now
                self.request(pool)
                self.assertAlmostEqual(self.now - start, 1.7 if cold else 0)
                self.assertEqual(self.host.call_count, 2 if cold else 1)
                self.assertEqual(self.spawn.call_count, self.host.call_count)
                self.assertEqual(self.methods, [b"POST", b"GET", b"POST"])
                self.assertEqual(self.negotiations, [[] if cold else ["120"]] * 3)
                self.now += 20
                pool._timer.fire()
                self.assertFalse(pool._idle)

    def test_only_newest_healthy_channel_lingers_until_twenty_seconds(self):
        pool = self.pool()
        with pool.response("POST", "/v1/messages", b"{}", {}) as response:
            self.request(pool)
            first = pool._idle[-1][1]
            response.read()
        second = pool._idle[-1][1]
        self.now += 10
        pool._timer.fire()
        self.assertIsNone(first.sock)
        self.assertIsNotNone(second.sock)
        self.assertEqual(len(pool._idle), 1)
        self.assertAlmostEqual(self.timer.call_args.args[0], 10)
        second.proc.peer.sendall(b"unexpected")
        self.request(pool)
        self.assertIsNone(second.sock)
        self.assertEqual(self.host.call_count, 3)
        self.assertEqual(self.methods, [b"POST"] * 3)

    def test_retained_channel_cannot_cross_container_generation(self):
        pool = self.pool()
        self.reply_headers = self.ACK
        self.request(pool)
        self.advance(pool, 90)
        pool.guest.cid = "b" * 64
        with self.assertRaises(http.client.NotConnected):
            self.request(pool)
        self.assertEqual(self.methods, [b"POST"])
        self.assertEqual(self.spawn.call_count, 1)
        self.assertFalse(pool._idle)

    def test_replacing_the_engine_invalidates_idle_and_cold_leases(self):
        pool = self.pool()
        self.request(pool)
        original = pool._idle[0][1]
        pool.guest.engine = ce.Engine(self.cfg, pool.guest.node)
        for _ in range(2):
            with self.assertRaises(http.client.NotConnected):
                self.request(pool)
        self.assertIsNone(original.sock)
        self.assertFalse(pool._idle)
        self.assertEqual(self.methods, [b"POST"])
        self.assertEqual(self.spawn.call_count, 1)
        self.host.assert_called_once_with()

    def test_slow_reap_cannot_send_on_a_lease_that_expired_during_wait(self):
        pool = self.pool()
        self.request(pool)
        original = pool._idle[0][1]
        self.now += 19

        def slow_close():
            self.now += 2
            raise OSError("synthetic disconnect")

        pool._idle.appendleft((0, SimpleNamespace(close=slow_close), 0))
        self.request(pool)
        self.assertIsNone(original.sock)
        self.assertEqual(self.host.call_count, 2)
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(self.methods, [b"POST", b"POST"])

    def test_returning_stream_replaces_the_lingering_channel(self):
        pool = self.pool()
        with pool.response("POST", "/v1/messages", b"{}", {}) as stream:
            self.request(pool, "GET")
            earlier = pool._idle[0][1]
            self.now += 10
            pool._timer.fire()
            self.now += 5
            self.assertIsNotNone(earlier.sock)
            self.assertEqual(stream.read(), b"{}")
        self.assertIsNone(earlier.sock)
        self.assertEqual(len(pool._idle), 1)
        self.now += 5
        pool._timer.fire()  # Original timer must not expire the replacement.
        self.request(pool)
        self.assertEqual(self.host.call_count, 2)
        self.assertEqual(self.methods, [b"POST", b"GET", b"POST"])


class SocketHandler(worker.Handler):
    # socketpair has no TCP_NODELAY. Leave all request checks unmodified.
    disable_nagle_algorithm = False


class Lifecycle(Case):
    def setUp(self):
        super().setUp()
        self.running = {}
        self.started = []
        self.requests = []
        self.server = worker.Server.__new__(worker.Server)
        self.server.fleet = self.registry
        self.server.token = ADMIN
        self.server.permit = HOST
        self.server.tickets = {}
        self.server.ticket_lock = threading.Lock()
        self.host = self.enterContext(
            patch.object(ce.Engine, "identifier", return_value=ENGINE)
        )
        self.enterContext(
            patch.object(ce, "bridge", return_value=Path("/fake/docker.sock"))
        )
        self.enterContext(
            patch.object(ce.Guest, "launch", autospec=True, side_effect=self.launch)
        )
        self.enterContext(
            patch.object(ce.Guest, "current", autospec=True, side_effect=self.current)
        )
        self.enterContext(patch.object(ce.Engine, "read", side_effect=self.engine))
        self.spawn.side_effect = self.relay
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.registry.close()

    def current(self, guest):
        live = self.running.get(guest.slot)
        if live and live[1].poll() is None:
            return live[2]
        return None

    def launch(self, guest, mode, progress, cancel):
        self.assertIsNone(self.current(guest))
        proc = ControlPipe(int(guest.runtime == "kvm"))
        self.started.append(guest.slot)
        cid = f"{len(self.started):064x}"
        self.running[guest.slot] = guest, proc, cid
        return proc

    def engine(self, *args, **kwargs):
        if args[0] == "exec" and args[-1] == "verify":
            guest = next(g for g, _, cid in self.running.values() if cid == args[1])
            return json.dumps(proof(guest))
        raise AssertionError("Unexpected command " + args[0])

    def relay(self, args, *, stdin, stdout, **kwargs):
        self.assertEqual(args[-5:-3], ["exec", "-i"])
        self.assertEqual(args[-2:], [ce.BINARY, "relay"])
        self.assertIs(stdin, stdout)
        peer = stdin.dup()
        peer.settimeout(3)
        totals = dict.fromkeys(offline.TOTALS, 0)
        totals.update(requests=7, p50_first_ms=None, cache_hit_rate=None)
        report = {
            "data": [{"id": "sonnet"}],
            "totals": totals,
            "today": totals,
            "record_errors": 0,
            "recent": [],
        }
        body = json.dumps(report).encode()
        peer.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )

        def wait(timeout):
            with peer:
                self.requests.append((args[-3], peer.recv(16384)))
            return 0

        return SimpleNamespace(wait=wait)

    def request(
        self, suffix="", data=None, *, expected=200, token=ADMIN, host=HOST, extra=""
    ):
        body = b"" if data is None else json.dumps(data).encode()
        method = "GET" if data is None else "POST"
        headers = (
            f"{method} /control/slots{suffix} HTTP/1.1\r\nHost: {host}\r\n"
            f"Content-Length: {len(body)}\r\n{extra}"
        )
        if token is not None:
            headers += f"X-Slot-Admin: {token}\r\n"
        client, server = socket.socketpair()
        with client, server:
            client.settimeout(3)
            client.sendall(headers.encode() + b"\r\n" + body)
            client.shutdown(socket.SHUT_WR)
            SocketHandler(server, ("127.0.0.1", 1), self.server)
            with http.client.HTTPResponse(client) as response:
                response.begin()
                payload = response.read()
                self.assertEqual(response.status, expected, (suffix, payload))
                self.assertIn("no-store", response.headers["Cache-Control"])
                self.assertNotIn(UPSTREAM.encode(), payload)
                self.assertNotIn(ADMIN.encode(), payload)
                return json.loads(payload)

    def await_state(self, identity, state):
        machine = self.registry.select(identity)
        deadline = time.monotonic() + 4
        while machine.public()["state"] != state and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(machine.public()["state"], state, machine.public())
        return machine

    def create(self, **changes):
        args = {**REQUEST, **changes}
        pending = self.request(data=args, expected=202)
        identity = pending["id"]
        self.assertEqual(pending["platform"], args["runtime_type"])
        self.request("/" + identity + "/v1/runtime", expected=404)
        commit = {"reservation_id": pending["reservation_id"]}
        if "upstream_key" in changes:
            commit["upstream_key"] = changes["upstream_key"]
        self.request(
            "/" + identity + "/commit", {"reservation_id": "mismatch"}, expected=409
        )
        self.request("/" + identity + "/commit", commit, expected=202)
        self.request(
            "/" + identity + "/commit", {**commit, "retry": True}, expected=202
        )
        return self.await_state(identity, "ready")

    def test_kvm_startup_probe_and_first_request_share_the_verified_relay(self):
        requests = []

        def warm_relay(args, *, stdin, stdout, **kwargs):
            self.assertIs(stdin, stdout)
            peer = stdin.dup()
            self.addCleanup(peer.close)
            peer.settimeout(2)
            return SimpleNamespace(peer=peer, wait=lambda timeout: peer.close())

        def answer(conn):
            peer = conn.proc.peer
            with peer.makefile("rb") as f:
                line = f.readline()
                headers = http.client.parse_headers(f)
                f.read(int(headers.get("content-length", 0)))
            requests.append(
                (
                    line.split()[:2],
                    conn.sock.gettimeout(),
                    headers.get("X-Orbit-Keepalive"),
                )
            )
            body = b'{"data":[{"id":"sonnet"}]}'
            peer.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nKeep-Alive: timeout=135\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            return http.client.HTTPConnection.getresponse(conn)

        self.spawn.side_effect = warm_relay
        with patch.object(
            ce.RelayHTTP, "getresponse", autospec=True, side_effect=answer
        ):
            machine = self.create()
            pool = machine._guest_pool
            self.assertTrue(pool.matches(8787, machine.process, machine.since))
            self.request("/slot5000/v1/messages", {"model": "sonnet"})
            self.assertIs(machine._guest_pool, pool)
            self.assertEqual(self.spawn.call_count, 1)
            self.assertEqual(
                requests,
                [
                    ([b"GET", b"/v1/models"], 35, "120"),
                    ([b"POST", b"/v1/messages"], ce.guest_http.RESPONSE_SECONDS, "120"),
                ],
            )
            self.spawn.side_effect = self.relay

    def test_administrator_boundary_commit_and_relay_use_only_local_key(self):
        self.request(data=REQUEST, token=None, expected=401)
        self.request(data=REQUEST, token="wrong", expected=401)
        self.request(data=REQUEST, extra=f"X-Slot-Admin: {ADMIN}\r\n", expected=401)
        self.request(data=REQUEST, host="outside.example", expected=403)
        self.request(
            data=REQUEST, extra="Origin: https://outside.example\r\n", expected=403
        )
        self.request("/slot2/v1/runtime", expected=404)
        self.request(data={**REQUEST, "first": 4999}, expected=400)
        self.assertFalse(self.registry.pending)
        machine = self.create()
        secret = machine.spec["key"]
        self.assertEqual(self.started, ["slot5000"])
        self.assertTrue(machine.public()["kvm_enabled"])
        guest, proc, cid = self.running["slot5000"]
        self.assertEqual(
            json.loads(proc.stdin.write.call_args.args[0])["client_key"], secret
        )
        self.request("/slot5000/v1/models", token=secret, expected=401)
        self.request("/slot5000/v1/models", extra="x-api-key: untrusted\r\n")
        self.assertNotIn(secret, json.dumps(self.request()))
        actual, raw = self.requests[-1]
        self.assertEqual(actual, cid)
        self.assertIn(b"x-api-key: " + secret.encode(), raw)
        self.assertNotIn(b"untrusted", raw)
        self.assertNotIn(ADMIN.encode(), raw)
        ticket = self.request("/slot5000/ticket", {})["ticket"]
        self.assertIs(self.server.take_ticket("slot5000", ticket), machine)
        self.invalid(403, self.server.take_ticket, "slot5000", ticket)
        with machine.connection():
            self.request("/slot5000/stop", {"confirm": True}, expected=409)
        self.request("/slot5000/delete", {"confirm": True}, expected=409)
        self.request("/slot5000/stop", {"confirm": True}, expected=202)
        self.await_state("slot5000", "stopped")
        self.assertTrue(machine.public()["can_delete"])
        self.assertEqual(machine.offline_usage()["totals"]["requests"], 7)
        self.assertNotIn(cid, fleet.private_text(guest.live))

    def test_recovery_preserves_volume_hardware_and_explicit_stop_without_reusing_keys(
        self,
    ):
        first = self.create()
        second = self.create(name="离线", mode="demo", runtime_type="docker")
        upstream = self.create(name="开发", mode="deepseek", upstream_key=UPSTREAM)
        old_ticket = self.server.ticket(first)
        second.stop()
        self.await_state("slot5001", "stopped")
        self.registry.close()
        self.registry = service.ClusterFleet(self.root)
        self.server.fleet = self.registry
        self.registry.recover()
        restored = self.await_state("slot5000", "ready")
        self.assertEqual(restored.container.hardware, first.container.hardware)
        self.assertEqual(restored.container.volume, first.container.volume)
        self.assertEqual(restored.spec["key"], first.spec["key"])
        self.assertEqual(self.started, ["slot5000", "slot5001", "slot5002", "slot5000"])
        self.invalid(403, self.server.take_ticket, "slot5000", old_ticket)
        self.await_state("slot5001", "stopped")
        sleeping = self.await_state("slot5002", "stopped")
        self.invalid(400, sleeping.start)
        self.assertEqual(fleet.private_text(upstream.container.active), "-")
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(UPSTREAM.encode(), path.read_bytes())
        self.request("/slot5001/delete", {}, expected=400)
        self.host.return_value = FOREIGN
        self.request("/slot5001/delete", {"confirm": True}, expected=503)
        self.host.return_value = ENGINE
        self.assertEqual(
            self.registry.select("slot5001").spec["key"], second.spec["key"]
        )
        retired = self.request("/slot5001/delete", {"confirm": True})
        self.assertEqual(retired, {"deleted": "slot5001", "recoverable": True})
        self.invalid(401, self.registry.auth, second.spec["key"])
        self.request("/slot5001/v1/runtime", expected=404)
        self.assertTrue((self.root / "retired" / "slot5001.json").is_file())
        fresh = service.ClusterFleet(self.root)
        pending = fresh.reserve_slot({**REQUEST, "name": "新槽"})
        self.assertEqual(pending.spec["id"], "slot5003")
        self.assertNotEqual(pending.spec["key"], second.spec["key"])


if __name__ == "__main__":
    unittest.main()
