#!/usr/bin/python3 -IBu
"""Single, non-root KVM process and private transports for one Orbit slot."""

import contextlib
import fcntl
import json
import os
import re
import select
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

VMM = 32272
DISK = Path("/vm/orbit")
RUN = Path("/run/orbit")
SEED = Path("/opt/orbit")
APP = SEED / "app.ext4"
SOCKET = RUN / "api.sock"
MODES = ("native", "demo", "deepseek")
SSH = "/usr/bin/ssh"
KVM = "/usr/bin/qemu-system-x86_64"
PORT = "12222"
STOP = threading.Event()


class Refused(Exception):
    """Only fixed, non-sensitive diagnostics may cross the container boundary."""


def require(condition, message):
    if not condition:
        raise Refused(message)


def canonical(value):
    if not isinstance(value, str):
        return False
    try:
        u = uuid.UUID(value)
    except ValueError:
        return False
    return str(u) == value and u.int != 0


@dataclass(frozen=True)
class Settings:
    uuid: str
    mac: str
    serial: str
    cpus: int
    ram: int
    disk: int

    @classmethod
    def load(cls, env):
        def get(name):
            return env.get("ORBIT_VM_" + name, "")

        def number(name, lower, upper):
            value = get(name)
            require(
                re.fullmatch(r"[1-9][0-9]{0,6}", value) and lower <= int(value) <= upper,
                "Invalid " + name,
            )
            return int(value)

        machine = get("UUID")
        mac = get("MAC").lower()
        serial = get("SERIAL")
        require(canonical(machine), "Invalid UUID")
        require(
            re.fullmatch(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}", mac)
            and int(mac[:2], 16) & 3 == 2,
            "Expected a locally administered unicast MAC",
        )
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,19}", serial), "Invalid serial")
        return cls(
            machine,
            mac,
            serial,
            number("CPUS", 1, 128),
            number("RAM_MIB", 512, 1048576),
            number("DISK_GB", 3, 65535),
        )

    def identity(self):
        return {"uuid": self.uuid, "mac": self.mac, "serial": self.serial}


def private_directory(path, *, existing=False):
    # The volume root stays owned by root. Never change ownership or follow
    # links in a pre-existing data tree while still privileged.
    if not existing:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            os.chown(path, VMM, VMM, follow_symlinks=False)
    st = path.lstat()
    require(
        stat.S_ISDIR(st.st_mode)
        and st.st_uid == st.st_gid == VMM
        and stat.S_IMODE(st.st_mode) == 0o700,
        "Invalid private directory",
    )


def drop_privileges():
    if os.getuid() == 0:
        os.setgroups([])
        os.setgid(VMM)
        os.setuid(VMM)
    require(
        os.getresuid() == (VMM,) * 3 and os.getresgid() == (VMM,) * 3,
        "Cannot isolate VM process",
    )
    os.chdir("/")
    os.environ.clear()
    os.environ.update(
        PATH="/usr/bin:/bin",
        HOME=str(RUN),
        LANG="C.UTF-8",
        TERM="xterm-256color",
        XDG_RUNTIME_DIR=str(RUN),
    )


def lock_file(path, *, wait=False):
    fd = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
    )
    handle = os.fdopen(fd, "wb")
    try:
        st = os.fstat(fd)
        require(
            stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_nlink == 1,
            "Invalid lock",
        )
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
    except BaseException:
        handle.close()
        raise
    return handle


def sync_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def run_quiet(args, timeout=120):
    subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=True,
    )


def prepare(settings, mode, *, volume=DISK, seed=SEED, existing=False):
    # A full, stand-alone qcow2 clone keeps old slots bootable after a runner
    # upgrade. Keep its matching kernel and initrd beside it for the same reason.
    target = volume / "system"
    manifest = {
        "version": 1,
        "mode": mode,
        "disk_gib": settings.disk,
        **settings.identity(),
    }
    files = {"kernel": "kernel", "initrd": "initrd", "disk.qcow2": "base.qcow2"}
    if not os.path.lexists(target):
        require(not existing, "Missing original KVM disk")
        require(
            not any(path.name != "instance.lock" for path in volume.iterdir()),
            "Unexpected or incomplete volume. Check it before retrying",
        )
        # Publish the complete set atomically. Failure never rewrites a
        # previously published disk, nor promotes a partially prepared disk.
        with tempfile.TemporaryDirectory(prefix=".new-", dir=volume) as temp:
            staging = Path(temp)
            for name, original in files.items():
                destination = staging / name
                run_quiet(
                    ["/usr/bin/cp", "--reflink=auto", "--sparse=always", seed / original, destination]
                )
                destination.chmod(0o600)
            run_quiet(
                ["/usr/bin/qemu-img", "resize", "-f", "qcow2", staging / "disk.qcow2", f"{settings.disk}G"]
            )
            (staging / "identity.json").write_text(json.dumps(manifest))
            for item in staging.iterdir():
                sync_file(item)
            sync_file(staging)
            staging.rename(target)
            sync_file(volume)
    require(stat.S_ISDIR(target.lstat().st_mode), "Invalid disk directory")
    for name in (*files, "identity.json"):
        st = (target / name).lstat()
        require(
            stat.S_ISREG(st.st_mode)
            and st.st_nlink == 1
            and st.st_uid == os.getuid()
            and st.st_size > 0,
            "Unexpected disk file",
        )
    require(
        json.loads((target / "identity.json").read_text()) == manifest,
        "This volume is bound to a different slot, mode or size",
    )
    return target


def qemu_args(settings, mode, kvm_fd, system):
    require(mode in MODES, "Invalid mode")
    network = "user,id=net,ipv6=off,hostfwd=tcp:127.0.0.1:12222-:22"
    if mode == "demo":
        network += ",restrict=on"
    # No fallback accelerator. CPUs remain paused until query-kvm succeeds.
    return [
        KVM,
        "-nodefaults", "-no-user-config", "-no-reboot", "-S",
        "-display", "none",
        "-machine", "q35",
        "-add-fd", f"fd={kvm_fd},set=1",
        "-accel", "kvm,device=/dev/fdset/1",
        "-cpu", "host",
        "-smp", str(settings.cpus),
        "-m", str(settings.ram),
        "-uuid", settings.uuid,
        "-kernel", str(system / "kernel"),
        "-initrd", str(system / "initrd"),
        "-append", (
            "root=/dev/vda rw rootfstype=ext4 console=ttyS0,115200n8 net.ifnames=0 quiet panic=5 "
            "systemd.mount-extra=/dev/vdb:/opt/orbit:ext4:ro,nosuid,nodev"
        ),
        "-drive", f"file={system}/disk.qcow2,format=qcow2,if=none,id=disk,discard=unmap",
        "-device", f"virtio-blk-pci,drive=disk,serial={settings.serial}",
        "-device", "virtio-rng-pci",
        "-netdev", network,
        "-device", f"virtio-net-pci,netdev=net,mac={settings.mac},romfile=",
        # Preserve the existing device order, including vda and the NIC.
        # QEMU opens this image read-only even if guest root remounts it.
        "-drive", f"file={APP},format=raw,if=none,id=app,readonly=on",
        "-device", "virtio-blk-pci,drive=app",
        "-fw_cfg", f"name=opt/orbit/client,file={RUN}/client.pub",
        "-serial", f"file:{RUN}/console",
        "-qmp", f"unix:{RUN}/qmp.sock,server=on,wait=off",
        "-sandbox", "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
    ]


def qmp(command, *, folder=RUN):
    # One short connection per command. A concurrent verify cannot consume
    # the shutdown response. QMP events may arrive between any two replies.
    def receive(stream):
        for _ in range(64):
            obj = json.loads(stream.readline(65536))
            if isinstance(obj, dict) and "event" not in obj:
                return obj
        raise Refused("Too many QMP events")

    with lock_file(folder / "qmp.lock", wait=True), socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(2)
        sock.connect(str(folder / "qmp.sock"))
        with sock.makefile("rb") as stream:
            require("QMP" in receive(stream), "Missing QMP greeting")
            for op in ("qmp_capabilities", command):
                sock.sendall(json.dumps({"execute": op}).encode() + b"\r\n")
                response = receive(stream)
                require("return" in response, "QMP command failed")
            return response["return"]


def kvm_status():
    status = qmp("query-kvm")
    require(
        isinstance(status, dict)
        and status.get("present") is True
        and status.get("enabled") is True,
        "Hardware KVM was not enabled",
    )
    return {"present": True, "enabled": True}


def ssh(action):
    require(action in (*MODES, "verify", "attach"), "Invalid guest operation")
    cmd = [
        SSH, "-F", "/dev/null", "-q", "-e", "none", "-S", "none",
        "-o", "IdentitiesOnly=yes",
        "-o", "IdentityAgent=none",
        "-o", "BatchMode=yes",
        "-o", "ForwardAgent=no",
        "-o", "ForwardX11=no",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "UpdateHostKeys=no",
        "-o", f"UserKnownHostsFile={RUN}/known_hosts",
        "-o", "GlobalKnownHostsFile=/dev/null",
        "-o", "ConnectTimeout=4",
        "-o", "ServerAliveInterval=10",
        "-o", "ServerAliveCountMax=3",
        "-i", str(RUN / "client"), "-p", PORT,
        "-tt" if action == "attach" else "-T",
    ]
    if action in MODES:
        # One persistent loopback forward for every relay process. No SSH
        # handshake per API call and no published port or public TCP listener.
        cmd += ["-o", "ExitOnForwardFailure=yes", "-L", f"{SOCKET}:127.0.0.1:8787"]
    return [*cmd, "slot@127.0.0.1", action]


def read_host_key(console):
    try:
        with console.open("rb") as reader:
            reader.seek(max(0, os.fstat(reader.fileno()).st_size - 65536))
            data = reader.read(65536)
    except FileNotFoundError:
        return None
    match = re.search(
        rb"(?:^|[\r\n])@orbit-host (ssh-ed25519 [A-Za-z0-9+/]{68})[\r\n]", data
    )
    return match[1] if match else None


def guest_identity(settings):
    response = subprocess.run(
        ssh("verify"),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=8,
        check=True,
    )
    require(len(response.stdout) <= 1024, "Invalid guest identity")
    report = json.loads(response.stdout)
    require(
        isinstance(report, dict)
        and canonical(report.get("boot_id"))
        and all(report.get(k) == v for k, v in settings.identity().items()),
        "Guest hardware identity mismatch",
    )
    return {**settings.identity(), "boot_id": report["boot_id"]}


def verify(settings):
    q = kvm_status()
    return {"kvm": True, "qmp": q, **guest_identity(settings)}


def start_cpus(proc):
    deadline = time.monotonic() + 20
    while not STOP.is_set() and proc.poll() is None and time.monotonic() < deadline:
        try:
            kvm_status()
        except (FileNotFoundError, ConnectionRefusedError):
            STOP.wait(0.05)
            continue
        qmp("cont")
        print("@orbit:kvm-enabled", flush=True)
        return
    raise Refused("KVM failed to start")


def wait_guest(proc, settings):
    deadline = time.monotonic() + 140
    pinned = False
    while not STOP.is_set() and proc.poll() is None and time.monotonic() < deadline:
        if not pinned:
            key = read_host_key(RUN / "console")
            if key:
                (RUN / "known_hosts").write_bytes(f"[127.0.0.1]:{PORT} ".encode() + key + b"\n")
                pinned = True
        if pinned:
            try:
                return guest_identity(settings)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                pass
        STOP.wait(0.2)
    raise Refused("Guest did not start its private SSH service")


def stop_process(proc, timeout=2):
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            return proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.wait()


def power_down(proc, booted, timeout=40):
    # Give logind the opportunity to close sessions and unmount filesystems.
    # A hard exit is a failure, never a successful stop.
    deadline = time.monotonic() + timeout
    while booted and proc.poll() is None and time.monotonic() < deadline:
        with contextlib.suppress(OSError, ValueError, Refused):
            qmp("system_powerdown")
        try:
            return proc.wait(timeout=2) == 0
        except subprocess.TimeoutExpired:
            continue
    if proc.poll() is None:
        with contextlib.suppress(OSError, ValueError, Refused):
            qmp("quit")
        stop_process(proc)
        return False
    return proc.returncode == 0


def native_config(line, lifetime):
    # Existing KVM disks keep their original guest files. Adapt the binding
    # before the private SSH handoff, without modifying the disk or CLI.
    from slot.proxy_bridge import cli_proxy

    try:
        config = json.loads(line)
        require(isinstance(config, dict), "Invalid guest configuration")
        upstream = config.get("proxy_url")
        endpoint = lifetime.enter_context(cli_proxy(upstream, kvm=True))
        if endpoint == upstream:
            return line
        config["proxy_url"] = endpoint
        return json.dumps(config, separators=(",", ":")).encode() + b"\n"
    except (ValueError, OSError, RecursionError):
        raise Refused("Invalid guest proxy configuration") from None


def managed(proc, mode):
    with contextlib.ExitStack() as lifetime:
        return _managed(proc, mode, lifetime)


def _managed(proc, mode, lifetime):
    # stdin is a dedicated lifetime pipe. The payload crosses it only once.
    # Closing it lets gateway.watch_parent finish the ledger before ACPI.
    client = subprocess.Popen(ssh(mode), stdin=subprocess.PIPE, bufsize=0, start_new_session=True)
    result = None
    try:
        pending = bytearray()
        configured = False
        poll = select.poll()
        poll.register(0, select.POLLIN | select.POLLHUP | select.POLLERR)
        while not STOP.is_set() and proc.poll() is None and client.poll() is None:
            if not poll.poll(150):
                continue
            chunk = os.read(0, 4096)
            if not chunk:
                break
            if mode == "native" and not configured:
                pending.extend(chunk)
                require(len(pending) <= 8192, "Guest configuration too long")
                if b"\n" not in pending:
                    continue
                require(pending.find(b"\n") == len(pending) - 1, "Invalid configuration frame")
                chunk = native_config(bytes(pending), lifetime)
                pending.clear()
                configured = True
            require(client.stdin.write(chunk) == len(chunk), "Short control write")
    finally:
        client.stdin.close()
        result = stop_process(client, timeout=7)
    return result


def boot(settings, mode, fd, *, existing=False):
    if mode == "demo":
        require(
            {name for _, name in socket.if_nameindex()} == {"lo"},
            "Use --network none for demo",
        )
    # Never allow a writable volume or a symlink to supply executable code.
    app = APP.lstat()
    require(
        stat.S_ISREG(app.st_mode)
        and app.st_uid == 0
        and stat.S_IMODE(app.st_mode) == 0o444
        and app.st_size == 16 * 1024 * 1024,
        "Invalid runner application disk",
    )
    system = prepare(settings, mode, existing=existing)
    run_quiet(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "orbit", "-f", RUN / "client"])
    with (RUN / "qemu.log").open("wb") as log:
        proc = subprocess.Popen(
            qemu_args(settings, mode, fd, system),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log,
            pass_fds=(fd,),
            start_new_session=True,
        )
    os.close(fd)
    booted = False
    try:
        start_cpus(proc)
        booted = True
        wait_guest(proc, settings)
        result = managed(proc, mode)
    finally:
        clean = power_down(proc, booted)
    return result if clean else 137


def relay(endpoint=SOCKET):
    # Preserve binary request and response bodies. The managed SSH connection
    # owns the Unix forward and the guest endpoint. Never reconnect a request.
    with socket.socket(socket.AF_UNIX) as stream:
        stream.connect(str(endpoint))

        def uplink():
            try:
                while data := os.read(0, 65536):
                    stream.sendall(data)
                stream.shutdown(socket.SHUT_WR)
            except OSError:
                with contextlib.suppress(OSError):
                    stream.shutdown(socket.SHUT_RDWR)

        threading.Thread(target=uplink, daemon=True).start()
        while data := stream.recv(65536):
            view = memoryview(data)
            while view:
                sent = os.write(1, view)
                if not sent:
                    return 1
                view = view[sent:]
    return 0


def lease_path(lease, folder=RUN):
    require(
        isinstance(lease, str) and re.fullmatch(r"[a-f0-9]{32}", lease),
        "Invalid terminal lease",
    )
    return folder / ("pty-" + lease)


def detach(lease, *, folder=RUN):
    # A zero-byte revocation in tmpfs also covers a detach racing a slow
    # docker exec. Never accept a PID or a command from the caller.
    token = lease_path(lease, folder)
    token.with_suffix(".closed").touch(mode=0o600, exist_ok=True)
    for _ in range(25):
        if not token.exists():
            return 0
        time.sleep(0.1)
    return 1


def attach(lease, *, folder=RUN):
    require(os.isatty(0) and os.isatty(1), "Use an interactive terminal")
    if lease is None:
        os.execv(SSH, ssh("attach"))
    token = lease_path(lease, folder)
    token.touch(mode=0o600, exist_ok=False)
    try:
        closed = token.with_suffix(".closed")
        require(not closed.exists(), "Terminal lease has ended")
        proc = subprocess.Popen(ssh("attach"))
        try:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            signal.signal(signal.SIGWINCH, lambda *_: proc.send_signal(signal.SIGWINCH))
            while not STOP.is_set() and not closed.exists():
                if proc.poll() is not None:
                    return proc.returncode
                STOP.wait(0.1)
        finally:
            if proc.poll() is None:
                proc.terminate()
            stop_process(proc)
    finally:
        token.unlink(missing_ok=True)
    return 0


def main():
    os.umask(0o077)
    existing = (
        len(sys.argv) == 3
        and sys.argv[1] in MODES
        and sys.argv[2] == "--existing-disk"
    )
    require(sys.platform == "linux" and (len(sys.argv) == 2 or existing), "Invalid arguments")
    action = sys.argv[1]
    require(action in (*MODES, "relay", "verify", "attach", "detach"), "Invalid action")
    lease = os.environ.get("ORBIT_PTY_LEASE")
    settings = Settings.load(os.environ) if action in (*MODES, "verify") else None
    if action in MODES:
        require(os.getuid() == 0 and not os.isatty(0), "Use docker run -i without a TTY")
        private_directory(RUN)
        private_directory(DISK, existing=existing)
        if existing:
            require(stat.S_ISDIR((DISK / "system").lstat().st_mode), "Missing original KVM disk")
        fd = os.open("/dev/kvm", os.O_RDWR | os.O_NOFOLLOW)
        require(stat.S_ISCHR(os.fstat(fd).st_mode), "Missing hardware KVM device")
    drop_privileges()
    if action == "relay":
        return relay()
    if action == "verify":
        print(json.dumps(verify(settings)))
        return 0
    if action == "detach":
        return detach(lease)
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())
    if action == "attach":
        return attach(lease)
    with lock_file(DISK / "instance.lock"):
        return boot(settings, action, fd, existing=existing)


if __name__ == "__main__":
    # -I excludes the current directory. Only import the image's read-only module.
    sys.path.insert(0, str(SEED))
    try:
        raise SystemExit(main())
    except Refused as exc:
        print(f"orbit-kvm: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        # No command lines, JSON, input, keys, or SSH diagnostics in Docker logs.
        print(f"orbit-kvm: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
