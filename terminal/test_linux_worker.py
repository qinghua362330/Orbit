"""Host and guest contracts. No Docker daemon, real CLI, account or upstream needed."""

import contextlib
import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import fleet
import linux_docker as engine
import linux_worker as service
import worker

ROOT = "/control/slots"
UPSTREAM = "synthetic-upstream-credential"
BASE = Path(__file__).resolve().parent

WATCH = r"""
import os, signal, sys, time
from pathlib import Path
src, folder = map(Path,sys.argv[1:3])
sys.path[:0]=[str(src/"linux"),str(src/"slot")]
from guest import interactive
def new_terminal():
    assert "KIN_PTY_LEASE" not in os.environ
    signal.signal(signal.SIGTERM,signal.SIG_IGN)
    (folder/"started").touch()
    time.sleep(12)
    return 0
raise SystemExit(interactive(new_terminal, folder=folder, host_uid=os.getuid()))
"""

# Spawn the actual managed guest and its Unix socket with a fake command
# transport. Never resolve or launch Claude. Use temporary loopback ports to
# avoid colliding with any local CLI, worker or parallel test run.
FAKE_GUEST = r"""
import contextlib, pathlib, sys
src=pathlib.Path(sys.argv[1])
run=pathlib.Path(sys.argv[2])
mode=sys.argv[3]
sys.path[:0]=[str(src/'linux'),str(src/'slot')]
import attach, gateway, guest, runtime
class Checked:
    def check(self): pass
def no_cli(*args,**kwargs):
    raise AssertionError("No user data or provider")
gateway.OfficialCLI=Checked
gateway.Gateway.enable_resident=lambda self,owner: None
runtime.Slot.launch=no_cli
attach.share_local_access=lambda *a, **kw: contextlib.nullcontext()
sys.argv=[sys.argv[0],"--managed","--"+mode,"--port","0"]
gateway.main(managed_listener=lambda g:guest.listener(g,run))
"""


class Simulated(engine.Container):
    def launch(self, mode, proxy_url=None):
        self.proxy_url = proxy_url
        self.provision()
        self.proc = subprocess.Popen(
            [sys.executable, "-IBu", "-c", FAKE_GUEST, str(BASE), str(self.run), mode],
            cwd=self.home,
            env={"HOME": str(self.home), "PATH": "/usr/bin:/bin"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            start_new_session=True,
        )
        return self.proc

    def current(self):
        if getattr(self, "proc", None) and self.proc.returncode is None:
            return "a" * 64
        return None

    def reap(self):
        if self.current():
            raise AssertionError("Managed guest remained after stdin closed")


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(
            self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))
        ).resolve()
        self.enterContext(
            patch.multiple(engine, GUEST=os.getuid(), GUEST_GROUP=os.getgid())
        )
        self.docker = self.enterContext(
            patch.object(engine, "execution", side_effect=AssertionError)
        )
        self.enterContext(patch.object(engine, "DOCKER", "/no/real/docker"))
        self.enterContext(patch.object(fleet.vm, "STATE", self.root))


class Isolation(Case):
    def setUp(self):
        super().setUp()
        self.guest = engine.Container(self.root, "slot2", "a" * 64)
        self.cli = self.root / "claude"
        self.image = "sha256:" + "b" * 64
        (self.root / "vm").mkdir(mode=0o700)

    def test_only_mount_guest_files_and_immutable_cli(self):
        cmd = self.guest.run_command("native", self.cli, self.image, "isolated")
        self.assertEqual(cmd[-2:], [self.image, "native"])
        self.assertEqual(cmd[cmd.index("--network") + 1], "isolated")
        self.assertEqual(cmd[cmd.index("--cap-drop") + 1], "ALL")
        self.assertIn("--read-only", cmd)
        self.assertIn("no-new-privileges:true", cmd)
        self.assertIn("--log-driver=none", cmd)
        self.assertNotIn("--privileged", cmd)
        self.assertNotIn("--publish", cmd)
        mounts = [cmd[i + 1] for i, value in enumerate(cmd) if value == "--mount"]
        self.assertEqual(
            mounts,
            [
                f"type=bind,src={self.guest.home},dst=/home/slot",
                f"type=bind,src={self.guest.run},dst=/run/cc-slot",
                f"type=bind,src={self.cli},dst=/home/slot/.local/bin/claude,readonly",
            ],
        )
        demo = self.guest.run_command("demo", self.cli, self.image, "isolated")
        self.assertEqual(demo[demo.index("--network") + 1], "none")
        for network in [
            "host",
            "bridge",
            "container:test",
            "--name",
            "/run/docker.sock",
        ]:
            with self.assertRaises(engine.DockerError):
                self.guest.run_command("native", self.cli, self.image, network)
        for bad in ["../slot", "slot0", "slot;pwd"]:
            with self.assertRaises(engine.DockerError):
                engine.Container(self.root, bad, "c" * 64)
        with self.assertRaises(engine.DockerError):
            self.guest.run_command(
                "native", self.root / "bad,src=/etc", self.image, "isolated"
            )

    def test_never_rebind_owner_or_follow_a_guest_symlink(self):
        self.guest.provision()
        self.guest.provision()
        other = engine.Container(self.root, "slot2", "b" * 64)
        with self.assertRaises(engine.DockerError):
            other.provision()
        self.assertFalse(os.path.lexists(self.cli))
        local = self.guest.home / ".local"
        local.rename(local.with_name("backup"))
        local.symlink_to(self.root)
        with self.assertRaises(engine.DockerError):
            self.guest.provision()
        self.assertFalse(os.path.lexists(self.root / "bin"))

    def test_no_reclaim_or_exec_when_name_is_shared_or_reused(self):
        cid = "b" * 64
        self.docker.side_effect = [cid, f"/{self.guest.name}|wrong|{self.guest.home}"]
        with self.assertRaises(engine.DockerError):
            self.guest.reap()
        self.assertEqual(
            [x.args[0] for x in self.docker.call_args_list], ["ps", "inspect"]
        )
        expected = f"/{self.guest.name}|{self.guest.tag}|{self.guest.home}"
        self.docker.side_effect = [cid, expected, cid, expected]
        with self.assertRaises(engine.DockerError):
            self.guest.attach_command("c" * 64, "f" * 32)
        cmd = self.guest.attach_command(cid, "f" * 32)
        self.assertEqual(
            cmd[-5:],
            [cid, "/usr/bin/python3", "-IB", "/opt/terminal/guest.py", "attach"],
        )
        self.assertNotIn("sh", cmd)
        self.assertNotIn("bash", cmd)

    def test_endpoint_rejects_replacement_even_before_sending_key(self):
        actual = self.root / "valid.sock"
        link = self.root / "link.sock"
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(actual))
            actual.chmod(0o600)
            sock.listen(1)
            link.symlink_to(actual)
            with self.assertRaises(OSError):
                service.UnixHTTP(link).connect()
            actual.chmod(0o666)
            with self.assertRaises(OSError):
                service.UnixHTTP(actual).connect()

    def test_terminal_child_dies_with_host_lease_even_if_it_ignores_term(self):
        with engine.terminal_lease(self.root) as name:
            proc = subprocess.Popen(
                [sys.executable, "-IBu", "-c", WATCH, str(BASE), str(self.root)],
                env={"KIN_PTY_LEASE": name},
                close_fds=True,
            )
            self.addCleanup(proc.wait, timeout=6)
            until = time.monotonic() + 4
            while (
                not (self.root / "started").exists()
                and proc.poll() is None
                and time.monotonic() < until
            ):
                time.sleep(0.02)
            self.assertTrue((self.root / "started").exists())
            self.assertIsNone(proc.poll())
            self.assertFalse((self.root / ("pty-" + name)).exists())
        self.assertEqual(proc.wait(timeout=5), 1)

    def test_lease_must_be_live_before_starting_terminal(self):
        name = "f" * 32
        path = self.root / ("pty-" + name)
        path.touch()
        path.chmod(0o444)
        result = subprocess.run(
            [sys.executable, "-IBu", "-c", WATCH, str(BASE), str(self.root)],
            env={"KIN_PTY_LEASE": name},
            check=False,
            capture_output=True,
            timeout=4,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "started").exists())

    def test_credential_file_is_private_and_single_value(self):
        cred = self.root / "worker"
        key = secrets.token_urlsafe(32)
        cred.write_text(key + "\n")
        cred.chmod(0o400)
        with patch.dict(os.environ, {"VM2API_TERMINAL_SECRET_FILE": str(cred)}):
            self.assertEqual(service.worker_token(), key)
            cred.chmod(0o644)
            with self.assertRaises(fleet.Invalid):
                service.worker_token()
            cred.chmod(0o600)
            cred.write_text(key + "\nextra")
            with self.assertRaises(ValueError):
                service.worker_token()
            cred.rename(self.root / "other")
            cred.symlink_to(self.root / "other")
            with self.assertRaises(OSError):
                service.worker_token()


class Lifecycle(Case):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(engine, "Container", Simulated))
        self.start_service()

    def start_service(self):
        self.registry = service.DockerFleet(self.root, reserve_native=True)
        self.registry.recover()
        self.server = worker.Server(self.registry)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self.thread.start()

    def close_service(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.registry.close()

    def tearDown(self):
        self.close_service()

    def request(self, action="", data=None, *, method=None, expected=200, auth=True):
        with contextlib.closing(
            http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=6)
        ) as c:
            headers = {"Content-Type": "application/json"}
            if auth:
                headers["X-Slot-Admin"] = self.server.token
            c.request(
                method or ("GET" if data is None else "POST"),
                ROOT + action,
                None if data is None else json.dumps(data),
                headers,
            )
            with c.getresponse() as r:
                payload = r.read()
                self.assertEqual(r.status, expected, (action, payload[:140]))
                self.assertNotIn(UPSTREAM.encode(), payload)
                self.assertNotIn(self.server.token.encode(), payload)
                return json.loads(payload)

    def reserve(self, name, mode, upstream=None):
        return self.request(
            data={"name": name, "mode": mode, "upstream_key": upstream}, expected=202
        )

    def create(self, name, mode, upstream=None):
        pending = self.reserve(name, mode, upstream)
        identity = pending["id"]
        path = "/" + identity + "/commit"
        data = {"reservation_id": pending["reservation_id"], "upstream_key": upstream}
        self.request(path, data, expected=202)
        retried = self.request(path, {**data, "retry": True}, expected=202)
        self.assertEqual(retried["id"], identity)
        self.await_state(identity, "ready")
        return identity

    def await_state(self, identity, expected):
        m = self.registry.select(identity)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if m.state in (expected, "error"):
                break
            time.sleep(0.03)
        self.assertEqual(m.state, expected, m.detail)

    def test_owner_reservation_is_native_only(self):
        self.request("/slot/v1/runtime", expected=404)
        self.request(auth=False, expected=401)
        first = self.reserve("Test", "demo")
        self.assertEqual(first["id"], "slot2")
        second = self.reserve("Owner", "native")
        self.assertEqual(second["id"], "slot")
        third = self.reserve("Deep", "deepseek", UPSTREAM)
        self.assertEqual(third["id"], "slot3")
        self.assertEqual(self.request()["data"], [])
        self.request(
            "/slot/abort", {"reservation_id": second["reservation_id"]}, expected=202
        )
        self.assertEqual(self.reserve("Owner", "native")["id"], "slot")
        skipped = self.registry.add("Other", "native", first=9, reserve=True)
        self.assertEqual(skipped.spec["id"], "slot9")
        self.docker.assert_not_called()

    def test_cannot_publish_demo_as_owner_by_changing_configuration(self):
        other = self.root / "other"
        fs = service.DockerFleet(other)
        self.assertEqual(fs.add("Local", "demo", start=False).spec["id"], "slot")
        with self.assertRaises(fleet.Invalid):
            service.DockerFleet(other, reserve_native=True)

    def test_delete_needs_confirmation_stopped_and_no_leases(self):
        m = self.registry.add("Idle", "native", start=False)
        for payload in (
            {},
            {"confirm": 1},
            {"confirm": False},
            {"confirm": True, "id": "slot2"},
        ):
            self.request("/slot/delete", payload, expected=400)
        m.active = 1
        self.request("/slot/delete", {"confirm": True}, expected=409)
        m.active = 0
        self.request("/slot/delete", {"confirm": True}, expected=401, auth=False)
        self.assertEqual(
            self.request("/slot/delete", {"confirm": True}),
            {"deleted": "slot", "recoverable": True},
        )
        self.request("/slot/v1/runtime", expected=404)
        with self.assertRaises(fleet.Invalid):
            m.start()
        self.assertEqual(
            self.registry.add("Other", "native", start=False).spec["id"], "slot2"
        )

    def test_crash_after_retire_never_reissues_a_guest(self):
        m = self.registry.add("First", "native", start=False)
        file = self.registry.file
        orig = file.read_bytes()
        self.registry.retire(m)
        file.write_bytes(orig)  # simulate loss of the final registry rewrite
        fs = service.DockerFleet(self.root, reserve_native=True)
        self.assertEqual(fs.public(), [])
        self.assertEqual(fs.add("Next", "native", start=False).spec["id"], "slot2")
        self.assertEqual(
            json.loads((self.root / "retired/slot.json").read_text())["spec"], m.spec
        )

    def test_full_worker_guest_recovery_isolation_and_snapshot(self):
        demo = self.create("Offline", "demo")
        native = self.create("Owner", "native")
        ds = self.create("Flash", "deepseek", UPSTREAM)
        self.assertEqual((demo, native, ds), ("slot2", "slot", "slot3"))
        slots = self.request()["data"]
        self.assertEqual(len(slots), 3)
        self.assertTrue(
            all(v["platform"] == "docker" and not v["can_delete"] for v in slots)
        )
        self.assertNotIn("key", slots[0])
        first = self.registry.select(native)
        other = self.registry.select(demo)
        self.assertNotEqual(first.container.home, other.container.home)
        self.assertEqual(self.request("/slot/v1/runtime")["mode"], "native")
        self.assertEqual(self.request("/slot/v1/models")["data"][0]["id"], "sonnet")
        self.assertEqual(
            self.request("/slot3/v1/models")["data"][0]["id"], "deepseek-flash"
        )
        self.request("/slot/delete", {"confirm": True}, expected=409)
        # Cross-slot keys do not unlock a different UDS.
        with contextlib.closing(service.UnixHTTP(first.container.sock)) as c:
            c.connect()
            c.request("GET", "/v1/models", headers={"x-api-key": other.spec["key"]})
            with c.getresponse() as r:
                self.assertEqual(r.status, 401)
                r.read()
        # Parallel outstanding work blocks the manual stop, including a PTY.
        with first.connection():
            self.request("/slot/stop", {"confirm": True}, expected=409)
        ticket = self.request("/slot/ticket", {})["ticket"]
        self.assertIs(self.server.take_ticket(native, ticket), first)
        with self.assertRaises(fleet.Invalid):
            self.server.take_ticket(native, ticket)
        workspace = first.container.home / "workspace" / "test-state"
        workspace.write_text("personal")
        self.request("/slot2/stop", {"confirm": True}, expected=202)
        self.await_state(demo, "stopped")
        self.assertTrue(self.request("/slot2/v1/runtime")["can_delete"])
        self.assertEqual(
            self.request("/slot2/snapshot")["report"]["totals"]["requests"], 0
        )
        self.close_service()
        self.start_service()
        self.await_state(native, "ready")
        self.await_state(demo, "stopped")
        self.await_state(ds, "stopped")
        self.assertEqual(workspace.read_text(), "personal")
        self.assertEqual(self.request("/slot/v1/overview")["totals"]["requests"], 0)
        self.request("/slot3/start", {}, expected=400)
        self.request("/slot2/delete", {"confirm": True})
        self.assertEqual(self.reserve("Rebuilt", "demo")["id"], "slot4")
        for file in self.root.rglob("*"):
            if file.is_file():
                self.assertNotIn(UPSTREAM.encode(), file.read_bytes())


if __name__ == "__main__":
    unittest.main()
