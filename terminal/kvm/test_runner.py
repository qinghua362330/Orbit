"""Offline tests. No Docker, KVM, network, account, model or actual SSH keys."""

import ast
import base64
import contextlib
import dataclasses
import importlib.machinery
import importlib.util
import io
import json
import os
import queue
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent


def module(name, file):
    loader = importlib.machinery.SourceFileLoader(name, str(HERE / file))
    spec = importlib.util.spec_from_loader(name, loader)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    loader.exec_module(result)
    return result


vm = module("orbit_test_runner", "runner.py")
init = module("orbit_test_init", "guest-init")
command = module("orbit_test_command", "guest-command.py")
CONFIG = {
    "ORBIT_VM_UUID": "646e195b-2a2c-4750-9729-fae208182368",
    "ORBIT_VM_MAC": "02:01:02:03:04:05",
    "ORBIT_VM_SERIAL": "ORBIT_20261225",
    "ORBIT_VM_CPUS": "2",
    "ORBIT_VM_RAM_MIB": "2048",
    "ORBIT_VM_DISK_GB": "12",
}
SETTINGS = vm.Settings.load(CONFIG)


@contextlib.contextmanager
def work():
    # Use a relative name for AF_UNIX on macOS, which has a short sun_path.
    with tempfile.TemporaryDirectory() as location, contextlib.chdir(location):
        yield Path(".")


class ConfigTests(unittest.TestCase):
    def test_parameters_are_typed_and_bounded(self):
        self.assertEqual(SETTINGS.cpus, 2)
        self.assertEqual(SETTINGS.disk, 12)
        for key, invalid in {
            "UUID": ("", "wrong", str(uuid.UUID(int=0)), "{" + SETTINGS.uuid + "}"),
            "MAC": ("01:00:00:00:00:00", "00:00:00:00:00:01", "02:00:00:00:00:aa,"),
            "SERIAL": ("", "x" * 21, "a,b", "abc\n", "-nic"),
            "CPUS": ("1x", "1.5", "-1", "0", "129"),
            "RAM_MIB": ("0", "511", "512 ", "99999999"),
            "DISK_GB": ("-1", "2", "1G", "003"),
        }.items():
            for item in invalid:
                with self.subTest(key=key, value=item), self.assertRaises(vm.Refused):
                    vm.Settings.load({**CONFIG, "ORBIT_VM_" + key: item})

    def test_hardware_only_and_private_ports(self):
        for mode in vm.MODES:
            args = vm.qemu_args(SETTINGS, mode, 33, Path("/vm/orbit/system"))
            self.assertIn("-S", args)
            self.assertEqual(args[args.index("-accel") + 1], "kvm,device=/dev/fdset/1")
            self.assertIn("fd=33,set=1", args)
            self.assertNotIn("tcg", " ".join(args))
            self.assertIn(SETTINGS.uuid, args)
            self.assertIn("serial=" + SETTINGS.serial, " ".join(args))
            self.assertIn("mac=" + SETTINGS.mac, " ".join(args))
            self.assertIn("name=opt/orbit/client,file=/run/orbit/client.pub", args)
            self.assertNotIn("-smbios", args)
            net = args[args.index("-netdev") + 1]
            self.assertEqual(net.count("hostfwd="), 1)
            self.assertIn("hostfwd=tcp:127.0.0.1:12222-:22", net)
            self.assertEqual("restrict=on" in net, mode == "demo")
            self.assertNotIn("8787", net)
        with self.assertRaises(vm.Refused):
            vm.qemu_args(SETTINGS, "sh", 99, Path("/bin"))

    def test_demo_requires_network_none_before_disk_access(self):
        with patch.object(socket, "if_nameindex", return_value=[(1, "lo"), (2, "eth0")]), \
             patch.object(vm, "prepare") as create, self.assertRaises(vm.Refused):
            vm.boot(SETTINGS, "demo", -1)
        create.assert_not_called()

    def test_runner_supplies_one_read_only_application_disk_after_root_and_nic(self):
        for mode in vm.MODES:
            with self.subTest(mode=mode):
                args = vm.qemu_args(SETTINGS, mode, 33, Path("/vm/orbit/system"))
                drives = [args[i + 1] for i, arg in enumerate(args) if arg == "-drive"]
                self.assertEqual(drives, [
                    "file=/vm/orbit/system/disk.qcow2,format=qcow2,if=none,id=disk,discard=unmap",
                    "file=/opt/orbit/app.ext4,format=raw,if=none,id=app,readonly=on",
                ])
                devices = [args[i + 1] for i, arg in enumerate(args) if arg == "-device"]
                self.assertEqual(devices[0], "virtio-blk-pci,drive=disk,serial=" + SETTINGS.serial)
                self.assertTrue(devices[-2].startswith("virtio-net-pci,"))
                self.assertEqual(devices[-1], "virtio-blk-pci,drive=app")
                cmdline = args[args.index("-append") + 1].split()
                self.assertIn("root=/dev/vda", cmdline)
                self.assertEqual(
                    [arg for arg in cmdline if arg.startswith("systemd.mount-extra=")],
                    ["systemd.mount-extra=/dev/vdb:/opt/orbit:ext4:ro,nosuid,nodev"],
                )
                self.assertEqual(command.API, "/opt/orbit")
                self.assertIn("After=local-fs.target", (HERE / "orbit-sshd.service").read_text())

    def test_invalid_application_image_rejected_before_touching_slot(self):
        good = dict(st_mode=stat.S_IFREG | 0o444, st_uid=0, st_size=16 * 1024 * 1024)
        with patch.object(vm, "APP") as image, patch.object(vm, "prepare") as prepare:
            for changes in (
                dict(st_mode=stat.S_IFLNK | 0o444),
                dict(st_mode=stat.S_IFREG | 0o644),
                dict(st_uid=vm.VMM),
                dict(st_size=4096),
            ):
                image.lstat.return_value = Mock(**(good | changes))
                with self.subTest(changes=changes), self.assertRaises(vm.Refused):
                    vm.boot(SETTINGS, "native", -1)
            prepare.assert_not_called()
            image.lstat.return_value = Mock(**good)
            prepare.side_effect = vm.Refused("stop before real disk access")
            with self.assertRaisesRegex(vm.Refused, "stop before real disk access"):
                vm.boot(SETTINGS, "native", -1)
            prepare.assert_called_once_with(SETTINGS, "native", existing=False)
            prepare.reset_mock()
            with self.assertRaisesRegex(vm.Refused, "stop before real disk access"):
                vm.boot(SETTINGS, "native", -1, existing=True)
            prepare.assert_called_once_with(SETTINGS, "native", existing=True)

    def test_guest_ssh_only_and_pinned(self):
        for action in (*vm.MODES, "attach", "verify"):
            cmd = vm.ssh(action)
            self.assertEqual(cmd[-2:], ["slot@127.0.0.1", action])
            self.assertIn("StrictHostKeyChecking=yes", cmd)
            self.assertIn("IdentityAgent=none", cmd)
            self.assertIn("ForwardAgent=no", cmd)
            self.assertEqual(cmd[cmd.index("-e") + 1], "none")
            self.assertEqual("-tt" in cmd, action == "attach")
            self.assertEqual("-L" in cmd, action in vm.MODES)
            if action in vm.MODES:
                self.assertEqual(cmd[cmd.index("-L") + 1], "/run/orbit/api.sock:127.0.0.1:8787")
        with self.assertRaises(vm.Refused):
            vm.ssh("attach; sh")

    def test_public_key_format_and_serial_console(self):
        synthetic = base64.b64encode(
            b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))
        )
        public = b"ssh-ed25519 " + synthetic
        self.assertEqual(init.public(public + b" orbit\n"), public)
        for bad in (b"", public + b"\n" + public, b"ssh-ed25519 " + b"A" * 68):
            with self.assertRaises(ValueError):
                init.public(bad)
        with work() as tmp:
            console = tmp / "console"
            self.assertIsNone(vm.read_host_key(console))
            console.write_bytes(b"bad @orbit-host " + public + b"\r\n")
            self.assertIsNone(vm.read_host_key(console))
            console.write_bytes(b"Booting\r\n@orbit-host " + public + b"\r\n")
            self.assertEqual(vm.read_host_key(console), public)

    def test_build_and_guest_policy(self):
        docker = (HERE / "Dockerfile").read_text()
        self.assertIn('vm2api.terminal.kvm="1"', docker)
        self.assertIn("official.OfficialCLI().check()", docker)
        self.assertNotIn("chmod 0444 /opt/orbit/*", docker)
        self.assertIn("setpriv --reuid=32272 --regid=32272", docker)
        self.assertIn("import slot.proxy_bridge", docker)
        self.assertIn("truncate -s 16M /app.ext4", docker)
        self.assertIn("-O ^has_journal -L orbit-app -d /guest/opt/orbit /app.ext4", docker)
        self.assertIn("e2fsck -fn /app.ext4", docker)
        self.assertIn("COPY --from=disk --chmod=0444 /app.ext4 /opt/orbit/app.ext4", docker)
        self.assertNotIn("EXPOSE ", docker)
        self.assertNotIn("VOLUME ", docker)
        for source in ("guest-init", "guest-command.py", "runner.py"):
            ast.parse((HERE / source).read_text())
        sshd = (HERE / "sshd_config").read_text().splitlines()
        for line in (
            "PermitRootLogin no",
            "PasswordAuthentication no",
            "AllowUsers slot",
            "PermitOpen 127.0.0.1:8787",
            "ForceCommand /usr/bin/python3 -IB /usr/local/lib/orbit/guest-command.py",
            "PermitUserRC no",
            "AllowTcpForwarding local",
        ):
            self.assertIn(line, sshd)


class DiskTests(unittest.TestCase):
    def setUp(self):
        self.volume = self.enterContext(work()).resolve()
        self.seed = self.volume / "seed"
        self.seed.mkdir()
        self.disk = self.volume / "vm"
        self.disk.mkdir()
        for name in ("base.qcow2", "kernel", "initrd"):
            (self.seed / name).write_bytes(name.encode())

    def prepare(self, settings=SETTINGS, mode="native"):
        return vm.prepare(settings, mode, volume=self.disk, seed=self.seed)

    @staticmethod
    def copy(args):
        if args[0] == "/usr/bin/cp":
            shutil.copyfile(args[-2], args[-1])
        elif args[0] == "/usr/bin/qemu-img" and args[1] == "resize":
            with args[-2].open("ab") as disk:
                disk.write(args[-1].encode())
        else:
            raise AssertionError("unexpected command")

    def test_existing_only_never_seeds_a_missing_disk(self):
        with patch.object(vm, "run_quiet") as command:
            with self.assertRaisesRegex(vm.Refused, "Missing original KVM disk"):
                vm.prepare(
                    SETTINGS, "native", volume=self.disk, seed=self.seed, existing=True
                )
            command.assert_not_called()
        self.assertEqual(list(self.disk.iterdir()), [])

    def test_durable_reuse_and_binding(self):
        (self.seed / "app.ext4").write_bytes(b"release-1")
        with patch.object(vm, "run_quiet", side_effect=self.copy):
            original = self.prepare()
        self.assertFalse((original / "app.ext4").exists())
        disk = original / "disk.qcow2"
        self.assertEqual(disk.read_bytes(), b"base.qcow212G")
        disk.write_bytes(b"persistent-data")
        (self.seed / "app.ext4").write_bytes(b"release-2")
        with patch.object(vm, "run_quiet") as run:
            self.assertEqual(self.prepare(dataclasses.replace(SETTINGS, cpus=4)), original)
            for name, change in (
                ("uuid", str(uuid.uuid4())),
                ("mac", "02:ff:ff:ff:ff:ff"),
                ("serial", "another"),
                ("disk", 13),
            ):
                with self.assertRaises(vm.Refused):
                    self.prepare(dataclasses.replace(SETTINGS, **{name: change}))
            with self.assertRaises(vm.Refused):
                self.prepare(mode="demo")
            run.assert_not_called()
        self.assertEqual(disk.read_bytes(), b"persistent-data")
        self.assertFalse((original / "app.ext4").exists())
        self.assertEqual((original / "kernel").read_bytes(), b"kernel")

    def test_failed_provision_is_not_published(self):
        with patch.object(vm, "run_quiet", side_effect=OSError()), self.assertRaises(OSError):
            self.prepare()
        self.assertEqual(list(self.disk.iterdir()), [])
        (self.disk / "unrecognized").write_text("preserve")
        with self.assertRaises(vm.Refused):
            self.prepare()
        self.assertEqual((self.disk / "unrecognized").read_text(), "preserve")

    def test_active_lock_and_symlink_fail_closed(self):
        lock = self.disk / "instance.lock"
        with vm.lock_file(lock):
            with self.assertRaises(BlockingIOError):
                vm.lock_file(lock)
        (self.disk / "system").symlink_to(self.seed, target_is_directory=True)
        with self.assertRaises(vm.Refused):
            self.prepare()

    def test_bad_private_directory_not_chowned(self):
        (self.disk / "linked").symlink_to(self.seed, target_is_directory=True)
        with patch.object(os, "chown") as chown, self.assertRaises(vm.Refused):
            vm.private_directory(self.disk / "linked")
        chown.assert_not_called()


class QmpTests(unittest.TestCase):
    def test_live_qmp_protocol_ignores_events(self):
        with work() as folder, socket.socket(socket.AF_UNIX) as listener:
            listener.bind("qmp.sock")
            listener.listen(1)
            listener.settimeout(3)
            got = []

            def serve():
                sock, _ = listener.accept()
                with sock, sock.makefile("rb") as stream:
                    sock.sendall(b'{"QMP":{}}\r\n')
                    for expected in (b"{}", b'{"enabled":true,"present":true}'):
                        got.append(json.loads(stream.readline())["execute"])
                        sock.sendall(b'{"event":"RTC_CHANGE"}\r\n{"return":' + expected + b"}\r\n")

            service = threading.Thread(target=serve, daemon=True)
            service.start()
            reply = vm.qmp("query-kvm", folder=folder)
            service.join(3)
            self.assertEqual(got, ["qmp_capabilities", "query-kvm"])
            self.assertEqual(reply, {"enabled": True, "present": True})

    def test_rejects_tcg_before_start_and_signal(self):
        child = Mock()
        child.poll.return_value = None
        for bad in (None, {}, {"enabled": False, "present": True}, {"enabled": 1, "present": True}):
            output = io.StringIO()
            with patch.object(vm, "qmp", return_value=bad) as call, \
                 contextlib.redirect_stdout(output), self.assertRaises(vm.Refused):
                vm.start_cpus(child)
            call.assert_called_once_with("query-kvm")
            self.assertEqual(output.getvalue(), "")

    def test_kvm_verified_before_cont_and_marker(self):
        child = Mock()
        child.poll.return_value = None
        output = io.StringIO()
        with patch.object(vm, "qmp", side_effect=[{"enabled": True, "present": True}, {}]) as call, \
             contextlib.redirect_stdout(output):
            vm.start_cpus(child)
        self.assertEqual([c.args[0] for c in call.call_args_list], ["query-kvm", "cont"])
        self.assertEqual(output.getvalue(), "@orbit:kvm-enabled\n")

    def test_shutdown_waits_for_guest_and_reports_forced_exit(self):
        proc = Mock()
        proc.poll.return_value = None
        proc.wait.return_value = 0
        with patch.object(vm, "qmp") as qmp:
            self.assertTrue(vm.power_down(proc, True))
            qmp.assert_called_once_with("system_powerdown")
            proc.terminate.assert_not_called()
        with patch.object(vm, "qmp") as qmp:
            self.assertFalse(vm.power_down(proc, True, timeout=0))
            qmp.assert_called_once_with("quit")

    def test_live_verification_is_bounded_and_checks_actual_identity(self):
        real = {**SETTINGS.identity(), "boot_id": str(uuid.uuid4())}
        answer = Mock(stdout=json.dumps({**real, "unexpected": "discard"}).encode())
        with patch.object(subprocess, "run", return_value=answer), \
             patch.object(vm, "qmp", return_value={"enabled": True, "present": True}):
            result = vm.verify(SETTINGS)
            self.assertEqual(set(result), {"kvm", "qmp", *real})
            self.assertIs(result["kvm"], True)
            for bad in ({**real, "uuid": str(uuid.uuid4())}, {**real, "serial": "other"}, {}):
                answer.stdout = json.dumps(bad).encode()
                with self.assertRaises(vm.Refused):
                    vm.verify(SETTINGS)


class TransportTests(unittest.TestCase):
    def setUp(self):
        # Mirror the runner's isolated import path when discovery uses -I.
        self.enterContext(patch.object(sys, "path", [str(HERE.parent), *sys.path]))

    def test_full_duplex_binary_relay_keeps_one_connection(self):
        with work(), socket.socket(socket.AF_UNIX) as listener:
            listener.bind("api.sock")
            listener.listen(1)
            listener.settimeout(5)
            code = (
                f"import sys;sys.path.insert(0,{str(HERE)!r});"
                "import runner;raise SystemExit(runner.relay('api.sock'))"
            )
            with subprocess.Popen(
                [sys.executable, "-IBu", "-c", code],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as child:
                sock, _ = listener.accept()
                with sock:
                    sock.settimeout(5)
                    for data in (b"\x00\xffbinary\r\n", bytes(range(256)) * 1500):
                        def send():
                            child.stdin.write(data)
                            child.stdin.flush()

                        writer = threading.Thread(target=send, daemon=True)
                        writer.start()
                        got = bytearray()
                        while len(got) < len(data):
                            part = sock.recv(16384)
                            self.assertTrue(part)
                            got.extend(part)
                        writer.join(5)
                        self.assertFalse(writer.is_alive())
                        self.assertEqual(got, data)
                        sock.sendall(b"reply")
                        self.assertEqual(child.stdout.read(5), b"reply")
                    child.stdin.close()
                    self.assertEqual(sock.recv(1), b"")
                    sock.sendall(b"last")
                self.assertEqual(child.stdout.read(4), b"last")
                self.assertEqual(child.wait(timeout=5), 0, child.stderr.read())

    def test_control_eof_reaches_managed_ssh(self):
        data = [b'{"client_key":"test","proxy_url":null}\n', b""]
        child = Mock()
        child.poll.return_value = None
        child.wait.return_value = 0
        child.stdin.write.return_value = len(data[0])
        poll = Mock()
        poll.poll.return_value = [(0, 1)]
        with patch.object(vm.subprocess, "Popen", return_value=child), \
             patch.object(vm.select, "poll", return_value=poll), \
             patch.object(os, "read", side_effect=data):
            self.assertEqual(vm.managed(child, "native"), 0)
        child.stdin.write.assert_called_once_with(data[0])
        child.stdin.close.assert_called_once()

    def test_native_guest_uses_wrapper_http_and_preserves_config_and_disk(self):
        config = dict(client_key="opaque", upstream_key=None, proxy_url="socks5h://a:b@127.0.0.1:1080")
        line = json.dumps(config).encode() + b"\n"
        with contextlib.ExitStack() as lifetime:
            message = vm.native_config(line, lifetime)
            self.assertNotIn(b"socks5", message)
            self.assertNotIn(b"a:b", message)
            forwarded = json.loads(message)
            self.assertEqual(forwarded["client_key"], "opaque")
            self.assertIsNone(forwarded["upstream_key"])
            self.assertRegex(forwarded["proxy_url"], r"^http://10\.0\.2\.2:[0-9]+$")
            self.assertTrue(message.endswith(b"\n"))
            address = ("127.0.0.1", int(forwarded["proxy_url"].split(":")[-1]))
            with socket.create_connection(address, timeout=2) as conn:
                conn.sendall(b"CONNECT bad.invalid:443 HTTP/1.1\r\n\r\n")
                self.assertIn(b"502", conn.recv(1024))
        with self.assertRaises(OSError):
            socket.create_connection(address, timeout=1).close()

    def test_native_ssh_configuration_split_across_reads_and_early_eof(self):
        config = b'{"proxy_url":"socks5://u:p@127.0.0.1:1080","client_key":"a"}\n'
        for chunks, count in (([config[:10], config[10:], b""], 1), ([config[:10], b""], 0)):
            child = Mock()
            child.poll.return_value = None
            child.wait.return_value = 0
            child.stdin.write.side_effect = len
            poll = Mock()
            poll.poll.return_value = [(0, 1)]
            with patch.object(vm.subprocess, "Popen", return_value=child), \
                 patch.object(vm.select, "poll", return_value=poll), \
                 patch.object(os, "read", side_effect=chunks):
                self.assertEqual(vm.managed(child, "native"), 0)
            self.assertEqual(child.stdin.write.call_count, count)
            if count:
                self.assertNotIn(b"u:p", child.stdin.write.call_args.args[0])
            child.stdin.close.assert_called_once()

    def test_native_proxy_fails_closed_without_exposing_config(self):
        with contextlib.ExitStack() as lifetime:
            for raw in (b"null", b"not-json", b'{"proxy_url":"socks5h://user:secret@bad:port"}',
                        b'{"proxy_url":"ftp://bad"}', b'{"proxy_url":false}'):
                with self.assertRaises(vm.Refused) as caught:
                    vm.native_config(raw, lifetime)
                self.assertNotIn("secret", str(caught.exception))
            for line in (b'{"proxy_url":"http://example.invalid:8020"}\n', b"{}\n"):
                self.assertEqual(vm.native_config(line, lifetime), line)

    def test_attach_disconnect_and_cancelled_lease(self):
        lease = "a" * 32
        with work() as folder, patch.object(os, "isatty", return_value=True), \
             patch.object(vm.signal, "signal"), patch.object(vm.subprocess, "Popen") as spawn:
            child = spawn.return_value
            child.poll.return_value = None
            result = queue.Queue()
            active = vm.lease_path(lease, folder)
            thread = threading.Thread(target=lambda: result.put(vm.attach(lease, folder=folder)), daemon=True)
            thread.start()
            timeout = time.monotonic() + 3
            while not spawn.called and time.monotonic() < timeout:
                time.sleep(0.02)
            self.assertTrue(active.exists())
            self.assertEqual(vm.detach(lease, folder=folder), 0)
            thread.join(3)
            self.assertEqual(result.get_nowait(), 0)
            child.terminate.assert_called_once()
            self.assertFalse(active.exists())
            self.assertEqual(vm.detach(lease, folder=folder), 0)
            with self.assertRaises(vm.Refused):
                vm.attach(lease, folder=folder)
            spawn.assert_called_once()
            for invalid in (None, "a", "../" + "a" * 32):
                with self.assertRaises(vm.Refused):
                    vm.detach(invalid, folder=folder)

    def test_guest_forced_command(self):
        gateway, attach = Mock(), Mock()
        with patch.object(os, "getuid", return_value=32271), \
             patch.object(os, "umask"), patch.object(os, "chdir"), \
             patch.object(sys, "path", sys.path[:]), patch.object(sys, "argv", []), \
             patch.dict(sys.modules, gateway=gateway, attach=attach), patch.object(os, "environ", {}):
            for tty, action in ((False, "attach"), (True, "native"), (True, "sh"), (False, "sh")):
                os.environ["SSH_ORIGINAL_COMMAND"] = action
                with patch.object(os, "isatty", return_value=tty):
                    self.assertEqual(command.main(), 2)
            gateway.main.assert_not_called()
            attach.main.assert_not_called()
            for action in vm.MODES:
                os.environ.update(SSH_ORIGINAL_COMMAND=action, PRIVATE_TEST_MARKER="ignored")
                with patch.object(os, "isatty", return_value=False):
                    command.main()
                self.assertNotIn("PRIVATE_TEST_MARKER", os.environ)
                self.assertEqual(sys.argv, ["gateway.py", "--managed", "--" + action])
            os.environ["SSH_ORIGINAL_COMMAND"] = "attach"
            with patch.object(os, "isatty", return_value=True):
                command.main()
            attach.main.assert_called_once()


if __name__ == "__main__":
    unittest.main()
