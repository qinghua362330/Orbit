"""Egress proxy binding: spec roundtrip, container env and the guest file.

No Docker, VM, gateway or real credential is involved.
"""

import http.client
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fleet
import linux_docker
import worker
from fleet import Invalid
from slot import proxyenv

URL = "socks5h://user:secret@203.0.113.9:1081"
CLEAN = "http://203.0.113.10:8080"


class Registry(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(fleet.Machine, "start", lambda *a, **k: None))
        self.registry = fleet.Fleet(self.root / "control")
        self.addCleanup(self.registry.close)

    def test_binding_travels_through_reserve_commit_and_public(self):
        reserved = self.registry.add(
            "出口", "native", reserve=True, proxy_id="px-7", proxy_url=URL
        )
        identity = reserved.spec["id"]
        self.assertEqual(reserved.spec["proxy_id"], "px-7")
        self.assertEqual(reserved.spec["proxy_url"], URL)
        # A reservation is invisible until the gateway commits it.
        self.assertEqual(self.registry.public(), [])

        machine = self.registry.finish(
            identity, True, reserved.reservation_id, None
        )
        self.assertEqual(machine.public()["proxy_id"], "px-7")
        self.assertEqual(self.registry.public()[0]["proxy_id"], "px-7")
        # The URL never leaves the worker: it is not part of the public view.
        self.assertNotIn("proxy_url", machine.public())

        stored = self.registry.file.read_text(encoding="utf8")
        self.assertIn("px-7", stored)
        reopened = fleet.Fleet(self.root / "control")
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.select(identity).spec["proxy_url"], URL)

    def test_slots_without_a_binding_keep_the_previous_shape(self):
        machine = self.registry.add("直连", "native", start=False)
        self.assertEqual(
            {key for key in machine.spec if key.startswith("proxy")}, set()
        )
        self.assertIsNone(machine.public()["proxy_id"])

    def test_a_local_egress_row_is_a_binding_without_a_proxy_address(self):
        # px-local / px-local-node-<node> are pool rows for a machine's own
        # address: they bind with an empty url and are persisted like any other.
        for proxy_id in ("px-local", "px-local-node-2281563d"):
            with self.subTest(proxy_id=proxy_id):
                machine = self.registry.add(
                    "本机出口-" + proxy_id,
                    "native",
                    start=False,
                    proxy_id=proxy_id,
                    proxy_url="",
                )
                self.assertEqual(machine.spec["proxy_id"], proxy_id)
                self.assertEqual(machine.spec["proxy_url"], "")
                self.assertEqual(machine.public()["proxy_id"], proxy_id)
                # reload keeps it valid
                fleet.Fleet(self.root / "control").close()
        # a local row must not carry a proxy url, and a real proxy id must
        machine = self.registry.add("直连", "native", start=False)
        with self.assertRaises(Invalid):
            self.registry.set_proxy(machine.spec["id"], "px-local", URL)
        with self.assertRaises(Invalid):
            self.registry.set_proxy(machine.spec["id"], "px-7", "")

    def test_change_and_clear_only_touch_an_idle_slot(self):
        machine = self.registry.add("出口", "native", start=False)
        identity = machine.spec["id"]
        with patch.object(machine, "start", lambda *a, **k: None):
            machine.state = "ready"
            with self.assertRaises(Invalid) as running:
                self.registry.set_proxy(identity, "px-7", URL)
            self.assertEqual(running.exception.code, 409)

        machine.state = "stopped"
        changed = self.registry.set_proxy(identity, "px-7", URL)
        self.assertEqual(changed.spec["proxy_id"], "px-7")
        self.assertEqual(changed.public()["proxy_id"], "px-7")

        cleared = self.registry.set_proxy(identity, None, None)
        self.assertNotIn("proxy_id", cleared.spec)
        self.assertNotIn("proxy_url", cleared.spec)
        self.assertIsNone(cleared.public()["proxy_id"])

    def test_rebinding_same_pool_entry_and_unbinding_survive_reload(self):
        vm = self.registry.add("中继", "native", start=False)
        other = self.registry.add("另一台", "native", start=False)
        identity = vm.spec["id"]
        original = vm.spec.copy()
        for entry, url, expect in [
            ("px-7", URL, ""),
            ("px-7", URL.replace("203.0.113.9", "192.0.2.8"), "203.0.113.9"),
            ("px-local", "", ""),
            (None, None, None),
        ]:
            with self.subTest(entry=entry, expect=expect):
                self.registry.set_proxy(identity, entry, url, expect)
                reopened = fleet.Fleet(self.root / "control")
                self.addCleanup(reopened.close)
                self.assertEqual(list(reopened.machines), [identity, other.spec["id"]])
                self.assertEqual(reopened.select(other.spec["id"]).spec, other.spec)
                spec = reopened.select(identity).spec
                self.assertEqual(spec, vm.spec)
                self.assertEqual(fleet.runtime_proxy(spec), url or None)
                self.assertEqual(spec.get("proxy_expect"), expect)
        self.assertEqual(vm.spec, original)

    def test_failed_rebind_leaves_previous_proxy_in_memory_and_on_disk(self):
        vm = self.registry.add("中继", "native", start=False, proxy_id="px-7", proxy_url=URL)
        original = vm.spec.copy()
        saved = self.registry.file.read_bytes()
        with patch.object(fleet, "write_private", side_effect=OSError):
            with self.assertRaises(OSError):
                self.registry.set_proxy(vm.spec["id"], "px-7", CLEAN, "192.0.2.1")
        self.assertEqual(vm.spec, original)
        self.assertEqual(self.registry.file.read_bytes(), saved)
        with self.assertRaises(Invalid):
            fleet.runtime_proxy({"proxy_id": "px-7", "proxy_url": ""})

    def test_malformed_bindings_are_rejected_before_any_state_changes(self):
        machine = self.registry.add("出口", "native", start=False)
        identity = machine.spec["id"]
        for proxy_id, proxy_url in [
            ("px-7", None),
            (None, URL),
            ("px 7", URL),
            ("../px", URL),
            ("p" * 65, URL),
            ("px-7", "ftp://203.0.113.9:21"),
            ("px-7", "socks5h://a"),
            ("px-7", URL + " " + URL),
            (7, URL),
        ]:
            with self.subTest(proxy_id=proxy_id, proxy_url=proxy_url):
                with self.assertRaises(Invalid) as error:
                    self.registry.set_proxy(identity, proxy_id, proxy_url)
                self.assertEqual(error.exception.code, 400)
        with self.assertRaises(Invalid):
            self.registry.add("坏", "native", start=False, proxy_id="px-7")

    def test_a_registry_with_half_a_binding_is_rejected(self):
        self.registry.add("出口", "native", start=False)
        stored = self.registry.file.read_text(encoding="utf8")
        specs = __import__("json").loads(stored)
        specs[0]["proxy_id"] = "px-7"
        fleet.write_private(self.registry.file, __import__("json").dumps(specs))
        with self.assertRaises(Invalid) as error:
            fleet.Fleet(self.root / "control")
        self.assertEqual(error.exception.code, 500)


class Container(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.container = linux_docker.Container(
            self.root, "slot", "a" * 64
        )

    def args(self, proxy_url):
        return self.container.run_command(
            "native",
            "/opt/vm2api/terminal-claude/bin/claude",
            "sha256:" + "b" * 64,
            "va-claude-private",
            proxy_url,
        )

    def test_socks_binding_does_not_enter_docker_args_or_inspect(self):
        for url in (URL, URL.replace("socks5h:", "socks5:")):
            argv = self.args(url)
            self.assertNotIn("--env", argv)
            self.assertFalse(any("secret" in value or "socks5" in value for value in argv))

    def test_a_bound_http_proxy_is_forced_on_every_proxy_variable(self):
        argv = self.args(CLEAN)
        pairs = dict(
            argv[i + 1].split("=", 1)
            for i, value in enumerate(argv)
            if value == "--env"
        )
        for name in proxyenv.NAMES:
            self.assertEqual(pairs[name], CLEAN, name)
        self.assertEqual(pairs["NO_PROXY"], "127.0.0.1,localhost,::1")
        self.assertEqual(pairs["no_proxy"], "127.0.0.1,localhost,::1")
        # The environment stays behind the image and the mode argument.
        self.assertEqual(argv[-2], "sha256:" + "b" * 64)
        self.assertEqual(argv[-1], "native")
        self.assertNotIn(CLEAN, argv)

    def test_an_unbound_slot_gets_no_proxy_environment(self):
        argv = self.args(None)
        self.assertNotIn("--env", argv)
        self.assertFalse([a for a in argv if "PROXY" in a])

    def test_an_unvalidated_url_never_reaches_the_docker_command(self):
        for bad in ["", "http://", "socks5h://h:1 --privileged"]:
            with self.assertRaises(linux_docker.DockerError):
                self.args(bad)


class GuestFile(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_write_read_clear_roundtrip(self):
        self.assertIsNone(proxyenv.read(self.home))
        proxyenv.write(URL, self.home)
        self.assertEqual(proxyenv.read(self.home), URL)
        gone = proxyenv.path(self.home)
        self.assertEqual(stat.S_IMODE(gone.lstat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(gone.parent.lstat().st_mode), 0o700)
        self.assertTrue(proxyenv.clear(self.home))
        self.assertIsNone(proxyenv.read(self.home))
        self.assertFalse(proxyenv.clear(self.home))

    def test_rewriting_replaces_the_previous_binding(self):
        proxyenv.write(URL, self.home)
        proxyenv.write(CLEAN, self.home)
        self.assertEqual(proxyenv.read(self.home), CLEAN)

    def test_a_world_readable_or_invalid_file_is_refused(self):
        proxyenv.write(URL, self.home)
        os.chmod(proxyenv.path(self.home), 0o644)
        with self.assertRaises(ValueError):
            proxyenv.read(self.home)
        os.chmod(proxyenv.path(self.home), 0o600)
        proxyenv.path(self.home).write_text("not-a-proxy\n", encoding="utf8")
        with self.assertRaises(ValueError):
            proxyenv.read(self.home)

    def test_a_symlink_is_never_followed(self):
        target = self.home / "elsewhere"
        target.write_text(URL + "\n", encoding="utf8")
        os.chmod(target, 0o600)
        proxyenv.path(self.home).parent.mkdir(mode=0o700, parents=True)
        os.symlink(target, proxyenv.path(self.home))
        with self.assertRaises(ValueError):
            proxyenv.read(self.home)

    def test_the_child_environment_carries_only_the_binding(self):
        proxyenv.write(URL, self.home)
        base = {"PATH": "/usr/bin:/bin", "HOME": str(self.home)}
        built = proxyenv.apply(base, self.home)
        self.assertEqual(built["HOME"], str(self.home))
        for name in proxyenv.NAMES:
            self.assertEqual(built[name], URL, name)
        self.assertEqual(built["NO_PROXY"], "127.0.0.1,localhost,::1")
        # The caller's dictionary is never mutated with a credential.
        self.assertNotIn("HTTP_PROXY", base)
        self.assertEqual(proxyenv.apply(base, str(self.home) + "-missing"), base)


class WorkerControl(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(fleet.vm, "STATE", root))
        self.enterContext(patch.object(fleet.Machine, "start", lambda *a, **k: None))
        self.registry = fleet.Fleet(root / "console")
        self.addCleanup(self.registry.close)
        self.server = worker.Server(self.registry)
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None):
        data = b"" if body is None else json.dumps(body).encode()
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=5
        )
        self.addCleanup(conn.close)
        conn.putrequest(method, path, skip_host=True)
        conn.putheader("Host", self.server.permit)
        conn.putheader("X-Slot-Admin", self.server.token)
        conn.putheader("Content-Length", str(len(data)))
        conn.endheaders(data)
        with conn.getresponse() as res:
            raw = res.read()
            if method == "POST" or not path.endswith("/proxy"):
                # Only the authenticated gateway may read the credential.
                self.assertNotIn(URL.encode(), raw)
            return res.status, json.loads(raw)

    def test_the_gateway_can_read_change_and_clear_the_binding(self):
        status, reserved = self.call(
            "POST",
            "/control/slots",
            {
                "name": "出口",
                "mode": "native",
                "first": 1,
                "proxy_id": "px-7",
                "proxy_url": URL,
                "proxy_expect": "203.0.113.9",
            },
        )
        self.assertEqual(status, 202)
        self.assertEqual(reserved["proxy_id"], "px-7")
        identity = reserved["id"]
        status, committed = self.call(
            "POST",
            f"/control/slots/{identity}/commit",
            {"reservation_id": reserved["reservation_id"]},
        )
        self.assertEqual(status, 202)
        self.assertEqual(committed["proxy_id"], "px-7")

        status, binding = self.call("GET", f"/control/slots/{identity}/proxy")
        self.assertEqual(status, 200)
        self.assertEqual(binding["proxy_url"], URL)
        self.assertEqual(binding["proxy_expect"], "203.0.113.9")

        machine = self.registry.select(identity)
        machine.state = "ready"
        status, refused = self.call(
            "POST", f"/control/slots/{identity}/proxy", {"proxy_id": None}
        )
        self.assertEqual(status, 409)
        machine.state = "stopped"

        status, cleared = self.call(
            "POST",
            f"/control/slots/{identity}/proxy",
            {"proxy_id": None, "proxy_url": None},
        )
        self.assertEqual(status, 202)
        self.assertIsNone(cleared["proxy_id"])
        status, binding = self.call("GET", f"/control/slots/{identity}/proxy")
        self.assertEqual(status, 200)
        self.assertIsNone(binding["proxy_id"])

    def test_a_control_route_is_never_reachable_without_the_worker_secret(self):
        status, _ = self.call("GET", "/control/slots")
        self.assertEqual(status, 200)
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=5
        )
        self.addCleanup(conn.close)
        conn.request("GET", "/control/slots", headers={"Host": self.server.permit})
        with conn.getresponse() as res:
            self.assertEqual(res.status, 401)
            res.read()


class Launchers(unittest.TestCase):
    def test_both_cli_launchers_read_the_guest_binding(self):
        # The guest runs these two modules from the slot package directory.
        directory = str(Path(__file__).resolve().parent / "slot")
        self.enterContext(patch.object(sys, "path", [directory, *sys.path]))
        for name in ("runtime", "attach"):
            module = __import__(name)
            self.assertEqual(module.apply_proxy.__module__, "proxyenv", name)
            self.assertEqual(module.apply_proxy.__name__, proxyenv.apply.__name__)


if __name__ == "__main__":
    unittest.main()
