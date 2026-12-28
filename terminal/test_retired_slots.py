"""Synthetic, socket-free recovery tests. No process, Docker or VM may start."""

import hashlib
import io
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cluster_engine as ce
import cluster_worker
import fleet
import linux_docker
import linux_worker
import worker
from kvm import runner


BINDING = "1" * 64
HOST = "fixture-machine"
IMAGE = "sha256:" + "a" * 64
STAMP = "2026-01-05T00:00:00Z"
FIELDS = {
    "id", "name", "mode", "engine", "node_id", "retired_ms", "binding",
    "revision", "proxy_id", "proxy_sha256",
}


class Recovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for module, name in (
            (subprocess, "run"), (subprocess, "Popen"), (socket, "create_connection"),
            (fleet.Machine, "start"), (ce.Guest, "reap"), (linux_docker.Container, "reap"),
        ):
            self.enterContext(patch.object(module, name, side_effect=AssertionError(name)))
        self.enterContext(patch.object(fleet.vm, "STATE", self.root))
        self.enterContext(patch.object(linux_docker, "GUEST", os.getuid()))
        self.local = self.enterContext(patch.object(linux_docker, "execution", side_effect=self._docker))
        self.remote = self.enterContext(patch.object(ce.Engine, "read", side_effect=self._engine))
        self.host = HOST
        self.stamp = STAMP
        self.owner = None
        self.volume = None
        self.busy = False
        self.named = False
        self.options = "plain"
        self.available = True
        self.registry = linux_worker.DockerFleet(self.root)

    def _docker(self, *args):
        if args[0] == "ps":
            if "--filter" in args:
                return "c" * 64 if self.named else ""
            return "b" * 64
        self.assertEqual(args[:4], ("inspect", "--type", "container", "--format"))
        if args[-1] == "c" * 64:
            return "foreign"
        self.assertEqual(args[-1], "b" * 64)
        self.assertIn(".Source", args[4])
        return "busy" if self.busy else ""

    def _engine(self, *args, **kwargs):
        self.assertFalse(kwargs.get("missing"), "do not turn an error into a missing volume")
        if args[0] == "info":
            return f"{self.host}|linux|amd64"
        if args[0] == "ps":
            if f"volume={self.volume}" in args:
                return "d" * 64 if self.busy else ""
            return "c" * 64 if self.named else ""
        if args[0] == "inspect":
            return "foreign"
        self.assertEqual(args[:3], ("volume", "inspect", "--format"))
        self.assertEqual(args[-1], self.volume)
        if not self.available:
            raise ce.EngineError("fixture volume missing")
        return f"{self.volume}|local|{self.owner}|{self.options}|{self.stamp}"

    def local_slot(self, **kwargs):
        m = self.registry.add("Fixture", "native", start=False, **kwargs)
        disk = m.container
        fleet.private_directory(disk.folder)
        fleet.write_private(disk.folder / "owner", disk.tag)
        disk.home.mkdir(mode=0o700)
        # macOS inherits the temporary directory's group, not getgid().
        self.enterContext(patch.object(linux_docker, "GUEST_GROUP", disk.home.stat().st_gid))
        fleet.write_private(disk.active, "-")
        return m

    def cluster_slot(self, runtime="kvm"):
        config = {
            "namespace": "e" * 16,
            "bridges": str(self.root / "bridges"),
            "images": {"kvm": {}, "docker": {}},
        }
        self.enterContext(patch.object(cluster_worker, "configuration", return_value=config))
        self.registry = cluster_worker.ClusterFleet(self.root)
        placement = {
            **ce.parse_location("node-synthetic", runtime, None),
            "engine": HOST,
            "uuid": "237f5733-32da-47c1-979f-deadbeefbeef",
        }
        m = self.registry.add("Test", "native", start=False, placement=placement, first=5000)
        self.owner = m.container.tag
        self.volume = m.container.volume
        fleet.write_private(m.container.stamp, self.owner)
        fleet.write_private(m.container.active, "-")
        return m

    def request(self, suffix, body=None, *, expected=200, headers=None, method=None):
        req = object.__new__(worker.Handler)
        req.server = SimpleNamespace(fleet=self.registry, permit="fixture", token="test-admin")
        req.path = "/control/slots/" + suffix
        req.command = method or ("GET" if body is None else "POST")
        req.headers = Message()
        req.sent = False
        req.headers["Host"] = req.server.permit
        req.headers["X-Slot-Admin"] = req.server.token
        for name, value in (headers or {}).items():
            req.headers[name] = value
        if body is None:
            body = b""
        elif not isinstance(body, bytes):
            body = json.dumps(body).encode()
        req.headers["Content-Length"] = str(len(body))
        req.rfile = io.BytesIO(body)
        result = []
        req.reply = lambda obj, code=200: result.append((code, obj))
        req.run()
        self.assertEqual(len(result), 1)
        status, obj = result[0]
        self.assertEqual(status, expected, (suffix, obj))
        return obj

    @staticmethod
    def confirmation():
        return {"confirm": True, "binding": BINDING, "expires_ms": time.time_ns() // 1_000_000 + 20_000}

    def retire(self, m):
        identity = m.spec["id"]
        self.assertEqual(
            self.request(identity + "/delete", self.confirmation()),
            {"deleted": identity, "recoverable": True},
        )
        self.local.reset_mock()
        self.remote.reset_mock()
        row, = self.request("trash")["data"]
        self.local.assert_not_called()
        self.remote.assert_not_called()
        self.assertEqual(set(row), FIELDS)
        self.assertEqual(row["id"], identity)
        self.assertEqual(row["binding"], BINDING)
        self.assertRegex(row["revision"], r"^[a-f0-9]{32}$")
        self.assertGreater(row["retired_ms"], 0)
        self.assertNotIn(m.spec["key"], json.dumps(row))
        return row

    @staticmethod
    def params(row):
        return {**Recovery.confirmation(), "revision": row["revision"], "binding": row["binding"]}

    def restore(self, row, *, expected=200):
        slot = row["id"]
        got = self.request(slot + "/restore", self.params(row), expected=expected)
        if expected == 200:
            self.assertEqual(got, {"restored": slot, "state": "stopped"})
            return self.registry.select(slot)
        self.assertNotIn(slot, self.registry.machines)
        self.assertTrue(self.registry._marker(slot).is_file())

    def test_placements_includes_pending_current_and_retired_in_one_snapshot(self):
        m = self.cluster_slot()
        live = {"active": ["node-synthetic"], "retired": []}
        archived = {"active": [], "retired": ["node-synthetic"]}
        self.remote.reset_mock()
        self.assertEqual(self.request("placements"), live)
        self.remote.assert_not_called()
        row = self.retire(m)
        self.assertEqual(self.request("placements"), archived)
        reserved = self.registry.add(
            "Not yet committed", "native", first=5000, reserve=True,
            placement={**m.spec["placement"], "node_id": "other-node"},
        )
        self.assertEqual(self.request("placements"), {**archived, "active": ["other-node"]})
        self.registry.finish(reserved.spec["id"], False, reserved.reservation_id)
        self.assertEqual(self.request("placements"), archived)
        self.remote.assert_not_called()
        self.restore(row)
        self.remote.reset_mock()
        self.assertEqual(self.request("placements"), live)
        self.remote.assert_not_called()
        self.request("placements?view=ready", expected=400)
        self.request("placements", b"y", method="GET", expected=413)
        self.request("placements", headers={"X-Slot-Admin": "other"}, expected=401)
        self.request("placements", headers={"X-Session-Id": "other"}, expected=400)
        self.request("placements", {}, expected=404)
        self.registry.closed = True
        self.request("placements", expected=503)

    def test_placements_during_inspection_cannot_report_an_empty_node(self):
        row = self.retire(self.cluster_slot())
        entered = threading.Event()
        release = threading.Event()
        inspect = self.registry._disk

        def pause(machine):
            entered.set()
            if not release.wait(5):
                raise AssertionError("inspection did not resume")
            return inspect(machine)

        with patch.object(self.registry, "_disk", side_effect=pause), ThreadPoolExecutor(1) as pool:
            job = pool.submit(self.restore, row)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.request("placements"), {"active": [], "retired": ["node-synthetic"]})
            finally:
                release.set()
            job.result(timeout=5)
        self.assertEqual(self.request("placements"), {"active": ["node-synthetic"], "retired": []})

    def test_stale_ownership_cannot_commit_after_slow_inspection(self):
        m = self.local_slot()
        for value, expected in [(None, 400), (True, 400), (1, 409), (2**53, 409)]:
            self.request("slot/delete", {**self.confirmation(), "expires_ms": value}, expected=expected)
        self.local.assert_not_called()
        clock = [0.0]
        inspect = self.registry._disk

        def slow(machine):
            value = inspect(machine)
            clock[0] += 90
            return value

        with patch.object(self.registry, "_disk", side_effect=slow), patch.object(time, "monotonic", lambda: clock[0]):
            self.request("slot/delete", self.confirmation(), expected=409)
        self.assertIs(self.registry.select("slot"), m)
        self.assertFalse(self.registry._marker("slot").exists())
        row = self.retire(m)
        with patch.object(self.registry, "_disk", side_effect=slow), patch.object(time, "monotonic", lambda: clock[0]):
            self.restore(row, expected=409)
        self.assertEqual(self.request("trash")["data"], [row])
        self.restore(row)

    def test_expiration_after_registry_flush_keeps_the_retired_record_authoritative(self):
        row = self.retire(self.local_slot())
        sync = linux_worker._sync
        clock = [0.0]

        def slow_sync(path):
            sync(path)
            if path == self.registry.directory:
                clock[0] += 90

        with patch.object(linux_worker, "_sync", side_effect=slow_sync), patch.object(time, "monotonic", lambda: clock[0]):
            self.restore(row, expected=409)
        self.registry = linux_worker.DockerFleet(self.root)
        self.assertNotIn("slot", self.registry.machines)
        self.assertEqual(self.request("trash")["data"], [row])
        self.restore(row)

    def test_legacy_marker_visible_not_reclaimable(self):
        m = self.registry.add("Old", "demo", start=False)
        self.request("slot/delete", {"confirm": True})
        self.assertEqual(
            set(json.loads(self.registry._marker("slot").read_text())), {"spec", "retired_ms"}
        )
        row, = self.request("trash")["data"]
        self.assertEqual(set(row), FIELDS)
        self.assertIsNone(row["binding"])
        self.assertIsNone(row["revision"])
        self.restore({**row, "binding": BINDING, "revision": "c" * 32}, expected=409)
        self.assertTrue(m.closed)
        self.assertEqual(self.registry.add("New", "demo", start=False).spec["id"], "slot2")

    def test_round_trip_never_boots_retains_ownership_and_private_metadata(self):
        proxy = "http://fixture.invalid:3128"
        m = self.local_slot(proxy_id="px-sample", proxy_url=proxy, proxy_expect="192.0.2.1")
        fleet.write_private(m.snapshot, "private-usage-fixture")
        fleet.write_private(m.management_file, "private-note-fixture")
        row = self.retire(m)
        self.assertEqual((row["engine"], row["node_id"]), ("docker", None))
        self.assertEqual(row["proxy_id"], "px-sample")
        self.assertEqual(row["proxy_sha256"], hashlib.sha256(proxy.encode()).hexdigest())
        self.assertNotIn("fixture.invalid", json.dumps(row))
        self.assertNotIn("192.0.2.1", json.dumps(row))
        original = self.registry._marker("slot").read_bytes()
        with self.assertRaises(fleet.Invalid):
            self.registry.auth(m.spec["key"])
        restored = self.restore(row)
        self.assertEqual(restored.spec, {**m.spec, "restored_revision": row["revision"]})
        self.assertIs(self.registry.auth(m.spec["key"]), restored)
        self.assertEqual(restored.snapshot.read_text(), "private-usage-fixture")
        self.assertEqual(restored.management_file.read_text(), "private-note-fixture")
        self.assertEqual(restored.container.home, m.container.home)
        self.assertIsNone(restored.process)
        self.assertTrue(m.closed)
        self.assertEqual(self.request("trash"), {"data": []})
        archived = self.registry._archive("slot") / (row["revision"] + ".json")
        self.assertEqual(archived.read_bytes(), original)
        self.assertEqual(archived.stat().st_mode & 0o777, 0o600)
        self.request("slot/restore", self.params(row), expected=409)
        self.registry = linux_worker.DockerFleet(self.root)
        self.registry.recover()
        loaded = self.registry.select("slot")
        self.assertEqual(loaded.state, "stopped")
        self.assertEqual(loaded.container.restored_disk, restored.container.restored_disk)
        self.assertNotIn("restored_revision", loaded.public())
        self.registry.set_proxy("slot", "px-local", "")
        newer = self.retire(loaded)
        self.assertEqual(newer["proxy_sha256"], hashlib.sha256(b"").hexdigest())
        self.assertNotEqual(newer["revision"], row["revision"])
        self.restore(row, expected=409)
        self.restore(newer)
        self.assertEqual(archived.read_bytes(), original)
        self.assertEqual(len(list(archived.parent.iterdir())), 2)

    def test_ambiguous_control_and_owner_changes_rejected_before_disk_access(self):
        m = self.local_slot()
        for body in (
            {"confirm": True, "binding": None}, {"confirm": 1},
            {"confirm": True, "binding": "A" * 64}, {"confirm": True, "key": "extra"},
            b'{"confirm":false,"confirm":true}',
        ):
            self.request("slot/delete", body, expected=400)
        self.local.assert_not_called()
        row = self.retire(m)
        params = self.params(row)
        for bad in (
            {"confirm": True}, {**params, "confirm": 1}, {**params, "binding": None},
            {**params, "revision": "A" * 32}, {**params, "binding": "f" * 63},
            {**params, "revision": "../somewhere"}, {**params, "key": "different"},
            {**params, "node_id": "another"}, {**params, "path": "/invalid"},
            {**params, "proxy_id": "proxy"}, {**params, "upstream_key": "invalid"},
            b'{"confirm":true,"confirm":true}',
        ):
            self.request("slot/restore", bad, expected=400)
        for wrong in ("slot01/restore", "slot1/restore", "slot/restore?", "slot/restore?a=1"):
            self.request(wrong, params, expected=400)
        self.request("trash?", expected=400)
        self.request("trash", b"x", method="GET", expected=413)
        self.request("trash", headers={"X-Slot-Admin": "other"}, expected=401)
        for header in ("X-Api-Key", "Authorization", "X-Session-ID"):
            self.request("slot/restore", params, expected=400, headers={header: "other"})
        for change in ({"binding": "c" * 64}, {"revision": "e" * 32}):
            self.request("slot/restore", {**params, **change}, expected=409)
        self.local.assert_not_called()
        self.registry.add("Fixture", "native", reserve=True)
        self.restore(row, expected=409)
        self.local.assert_not_called()

    def test_not_idle_or_unconfirmed_stop_is_never_retired(self):
        m = self.local_slot()
        for field, value in (
            ("active", 1), ("state", "ready"), ("process", object()), ("owns_vm", True),
        ):
            with patch.object(m, field, value):
                self.request("slot/delete", self.confirmation(), expected=409)
        fleet.write_private(m.container.active, m.container.tag)
        self.request("slot/delete", self.confirmation(), expected=409)
        self.local.assert_not_called()
        self.assertIs(self.registry.select("slot"), m)
        self.assertEqual(self.registry.trash(), [])

    def test_bind_mount_conflict_wrong_owner_and_lost_home_block_restore(self):
        m = self.local_slot()
        row = self.retire(m)
        self.busy = True
        self.restore(row, expected=503)
        self.busy = False
        self.named = True
        self.restore(row, expected=503)
        self.named = False
        fleet.write_private(m.container.folder / "owner", "b" * 64)
        self.restore(row, expected=503)
        fleet.write_private(m.container.folder / "owner", m.container.tag)
        original = m.container.home
        saved = original.rename(original.with_name("original"))
        self.restore(row, expected=503)
        self.assertFalse(original.exists())
        original.mkdir(mode=0o700)
        self.restore(row, expected=409)
        original.rename(original.with_name("replacement"))
        saved.rename(original)
        restored = self.restore(row)
        original.rename(saved)
        with self.assertRaises(OSError):
            restored.container.provision()
        self.assertFalse(original.exists())

    def test_unknown_or_corrupt_marker_blocks_inventory_and_renamed_slot_cannot_restore(self):
        m = self.local_slot()
        row = self.retire(m)
        marker = self.registry._marker("slot")
        old = marker.read_text()
        data = json.loads(old)
        for invalid in (
            "{", "null", old.replace('"Fixture"', '"Other"'),
            json.dumps({**data, "binding": "a" * 64}),
            json.dumps({**data, "extra": 1}),
            json.dumps({"spec": {**m.spec, "id": "slot2"}, "retired_ms": 10}),
            json.dumps({"spec": m.spec, "retired_ms": True}),
        ):
            fleet.write_private(marker, invalid)
            self.request("trash", expected=503)
            self.restore(row, expected=503)
        fleet.write_private(marker, old)
        fleet.write_private(self.registry.retired / "malformed", "opaque")
        self.request("trash", expected=503)
        self.local.assert_not_called()

    def test_crash_during_restore_keeps_marker_authoritative_and_allows_retry(self):
        m = self.local_slot()
        prior = self.registry.file.read_bytes()
        row = self.retire(m)
        self.registry.file.write_bytes(prior)
        self.registry = linux_worker.DockerFleet(self.root)
        self.assertEqual(self.registry.public(), [])
        with patch.object(os, "rename", side_effect=OSError("synthetic power loss")):
            self.restore(row, expected=502)
        self.registry = linux_worker.DockerFleet(self.root)
        self.assertEqual(self.registry.public(), [])
        self.assertEqual(self.registry.trash(), [row])
        other = self.registry.add("Second", "demo", reserve=True)
        self.assertEqual(other.spec["id"], "slot2")
        self.restore(row)
        self.registry = linux_worker.DockerFleet(self.root)
        self.assertEqual(self.registry.select("slot").state, "stopped")
        self.assertFalse(self.registry._available("slot", "native"))
        archive = self.registry._archive("slot")
        archive.rename(archive.with_name("missing-archive"))
        with self.assertRaises(fleet.Invalid):
            linux_worker.DockerFleet(self.root)

    def test_damaged_archive_blocks_inventory_and_cannot_be_silently_replaced(self):
        row = self.retire(self.cluster_slot())
        current = self.restore(row)
        directory = self.registry._archive(row["id"])
        record = directory / (row["revision"] + ".json")
        saved = record.read_text()
        self.remote.reset_mock()
        fleet.write_private(record, saved.replace('"Test"', '"Other"'))
        self.request("trash", expected=503)
        self.remote.assert_not_called()
        with self.assertRaises(fleet.Invalid):
            cluster_worker.ClusterFleet(self.root)
        fleet.write_private(record, saved)
        fleet.write_private(directory / "unknown.json", saved)
        self.request("trash", expected=503)
        self.request(
            row["id"] + "/delete", self.confirmation(), expected=503
        )
        self.assertIs(self.registry.select(row["id"]), current)
        self.assertEqual(record.read_text(), saved)

    def test_concurrent_restore_issues_one_registration_and_no_new_key(self):
        m = self.local_slot()
        row = self.retire(m)
        barrier = threading.Barrier(2)
        inspect = linux_docker.Container.disk_proof

        def inspect_together(container):
            result = inspect(container)
            barrier.wait(timeout=3)
            return result

        def attempt():
            try:
                return self.registry.restore(
                    "slot", revision=row["revision"], binding=BINDING, deadline=time.monotonic() + 20
                )
            except fleet.Invalid as error:
                return error.code

        with (
            patch.object(linux_docker.Container, "disk_proof", inspect_together),
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            futures = [workers.submit(attempt) for _ in range(2)]
            outcomes = [result.result(timeout=5) for result in futures]
        self.assertCountEqual(outcomes, [409, {"restored": "slot", "state": "stopped"}])
        self.assertEqual(self.registry.select("slot").spec["key"], m.spec["key"])
        self.assertEqual(len(json.loads(self.registry.file.read_text())), 1)
        self.assertEqual(len(list(self.registry._archive("slot").iterdir())), 1)

    def test_registry_drift_does_not_overwrite_other_slots(self):
        row = self.retire(self.local_slot())
        self.registry.add("Other", "demo", start=False)
        fleet.write_private(self.registry.file, "[]")
        self.restore(row, expected=503)
        self.assertEqual(self.registry.file.read_text(), "[]")

    def test_orphaned_control_markers_reserve_their_slot_numbers(self):
        for slot, suffix in (("slot", ".active"), ("slot2", ".volume"), ("slot3", ".live")):
            fleet.write_private(self.registry.directory / (slot + suffix), "offline")
        self.assertEqual(self.registry.add("New", "demo", reserve=True).spec["id"], "slot4")

    def test_restored_launch_rechecks_volume_after_network_and_never_evicts(self):
        guest = self.restore(self.retire(self.cluster_slot())).container
        with (
            patch.object(guest.engine, "image", return_value=IMAGE) as load,
            patch.object(guest, "ensure_network", side_effect=lambda: setattr(self, "available", False)),
        ):
            self.named = True
            with self.assertRaises(ce.EngineError):
                guest.launch("native", lambda _: None, threading.Event())
            load.assert_not_called()
            self.named = False
            with self.assertRaisesRegex(ce.EngineError, "fixture volume missing"):
                guest.launch("native", lambda _: None, threading.Event())
            load.assert_called_once()
        self.assertFalse(self.available)

    def test_cluster_docker_round_trip_missing_stamp_never_creates_a_volume(self):
        m = self.cluster_slot("docker")
        row = self.retire(m)
        self.assertEqual((row["engine"], row["node_id"]), ("docker", "node-synthetic"))
        self.assertIsNone(row["proxy_sha256"])
        restored = self.restore(row)
        self.assertEqual(restored.container.run_args(IMAGE, "native")[-2:], [IMAGE, "native"])
        self.registry = cluster_worker.ClusterFleet(self.root)
        self.registry.recover()
        guard = self.registry.select(row["id"]).container
        self.assertEqual(guard.restored_disk, restored.container.restored_disk)
        guard.ensure_volume()
        guard.stamp.rename(guard.stamp.with_suffix(".saved"))
        with self.assertRaises(FileNotFoundError):
            guard.ensure_volume()
        self.assertFalse(guard.stamp.exists())

    def test_kvm_refuses_different_node_volume_metadata_busy_or_unconfirmed_stop(self):
        m = self.cluster_slot()
        self.assertEqual(m.container.run_args(IMAGE, "native")[-2:], [IMAGE, "native"])
        row = self.retire(m)
        self.assertEqual((row["engine"], row["node_id"]), ("kvm", "node-synthetic"))
        self.assertNotIn(HOST, json.dumps(row))
        for field, value in (
            ("host", "other-engine"), ("owner", "d" * 64), ("busy", True),
            ("named", True), ("options", "custom"), ("available", False),
            ("stamp", "invalid"),
        ):
            with self.subTest(field=field), patch.object(self, field, value):
                self.restore(row, expected=503)
        with patch.object(self, "stamp", "2026-01-07T00:00:00Z"):
            self.restore(row, expected=409)
        fleet.write_private(m.container.active, m.container.tag)
        self.restore(row, expected=409)
        fleet.write_private(m.container.active, "-")
        restored = self.restore(row)
        self.assertEqual(restored.spec["placement"], m.spec["placement"])
        args = restored.container.run_args(IMAGE, "native")
        self.assertEqual(args[-3:], [IMAGE, "native", "--existing-disk"])
        self.available = False
        with self.assertRaises(ce.EngineError):
            restored.container.ensure_volume()

    def test_kvm_original_system_required_and_manifest_bound(self):
        m = self.cluster_slot()
        cfg = runner.Settings(**m.container.hardware, cpus=2, ram=3072, disk=12)
        volume = self.root / "volume"
        with self.assertRaises(FileNotFoundError):
            runner.private_directory(volume, existing=True)
        self.assertFalse(volume.exists())
        volume.mkdir()
        with self.assertRaisesRegex(runner.Refused, "Missing original"):
            runner.prepare(cfg, "native", volume=volume, existing=True)
        self.assertEqual(list(volume.iterdir()), [])
        system = volume / "system"
        system.mkdir()
        for name in ("kernel", "initrd", "disk.qcow2"):
            (system / name).write_text("offline fixture")
        manifest = {"version": 1, "mode": "native", "disk_gib": 12, **cfg.identity()}
        (system / "identity.json").write_text(json.dumps(manifest))
        self.assertEqual(runner.prepare(cfg, "native", volume=volume, existing=True), system)
        with self.assertRaises(runner.Refused):
            runner.prepare(cfg, "demo", volume=volume, existing=True)
        (system / "disk.qcow2").rename(system / "saved.qcow2")
        with self.assertRaises(FileNotFoundError):
            runner.prepare(cfg, "native", volume=volume, existing=True)
        self.assertFalse((system / "disk.qcow2").exists())


if __name__ == "__main__":
    unittest.main()
