"""Transport to a selected vm2api node through its existing private Docker bridge.

The browser specifies a registered node ID, never an endpoint, port, image or
command. All persistent storage on the node is an owned Docker volume. The
gateway's registry binds the node and its engine ID before the first launch.
"""

import contextlib
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import threading
import time
import uuid
import weakref
from concurrent.futures import Future
from pathlib import Path

import fleet
import guest_http
from fleet import Invalid, private_text, write_private
from linux_docker import CONTAINER, DOCKER, ENV, parameter
from linux_docker import proxy_env_args as linux_docker_proxy_env

NODE = re.compile(r"[a-z0-9-]{1,64}")
ENGINE = re.compile(r"[a-zA-Z0-9:-]{8,128}")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
FIRST = 5000
BINARY = "/usr/local/bin/orbit-guest"
LIMITS = {"2g", "3g", "4g", "8g", "16g"}
ENGINE_READ_SECONDS = 22


class EngineError(OSError):
    """Do not propagate the contents of Docker stderr, SSH errors or user data."""


def ensure(value):
    if not value:
        raise EngineError("Cluster runtime validation failed")


def valid_image_ids(ids):
    # The export contains a config digest and up to two OCI descriptors.
    return (
        isinstance(ids, list)
        and 1 <= len(ids) <= 3
        and all(isinstance(d, str) and DIGEST.fullmatch(d) for d in ids)
    )


def verify_kvm(raw, hardware):
    def invalid_number(_):
        raise EngineError("Non-finite number in KVM verification response")

    def unique(pairs):
        fields = dict(pairs)
        ensure(len(fields) == len(pairs))
        return fields

    try:
        ensure(isinstance(raw, str) and len(raw) <= 4096)
        info = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_number)
        ensure(isinstance(info, dict) and info.get("kvm") is True)
        qmp = info.get("qmp")
        ensure(
            isinstance(qmp, dict)
            and qmp.get("enabled") is True
            and qmp.get("present") is True
        )
        boot = info.get("boot_id")
        ensure(isinstance(boot, str) and len(boot) == 36)
        parsed = uuid.UUID(boot)
        ensure(parsed.int and str(parsed) == boot)
        ensure(all(info.get(k) == v for k, v in hardware.items()))
    except (ValueError, RecursionError):
        raise EngineError("Invalid KVM verification response") from None


def parse_location(node, runtime, machine):
    if (
        not isinstance(node, str)
        or not NODE.fullmatch(node)
        or runtime not in ("docker", "kvm")
        or (node == "local" and runtime == "docker")
    ):
        raise Invalid(400, "请选择已登记的目标节点和运行形态。")
    result = {"node_id": node, "runtime_type": runtime}
    if runtime == "docker":
        if machine is not None:
            raise Invalid(400, "Docker 不使用虚拟机规格。")
        return result
    if machine is None:
        machine = {}
    if not isinstance(machine, dict) or set(machine) - {"memory", "vcpus", "disk_gb"}:
        raise Invalid(400, "KVM 规格不正确。")
    memory = machine.get("memory", "3g")
    cpus = machine.get("vcpus", 2)
    disk = machine.get("disk_gb", 12)
    if (
        not isinstance(memory, str)
        or memory not in LIMITS
        or type(cpus) is not int
        or not 1 <= cpus <= 16
        or type(disk) is not int
        or not 8 <= disk <= 200
    ):
        raise Invalid(400, "请检查内存、CPU 核数与磁盘大小。")
    result["machine"] = {"memory": memory, "vcpus": cpus, "disk_gb": disk}
    return result


def identity(seed):
    # Unique, stable and locally administered. No emulation of a vendor's OUI.
    ident = uuid.UUID(seed)
    ensure(str(ident) == seed and ident.version == 4)
    addr = bytes([0x02]) + ident.bytes[-5:]
    return {"uuid": str(ident), "mac": addr.hex(":"), "serial": "ORB" + ident.hex[:16]}


def slot_id(value):
    return (
        isinstance(value, str)
        and fleet.ID.fullmatch(value)
        and len(value) == 8
        and int(value[4:]) >= FIRST
    )


def bridge(base, node):
    if not isinstance(node, str) or not NODE.fullmatch(node):
        raise EngineError
    if node == "local":
        path = Path("/run/docker.sock")
    else:
        root = Path(base)
        ensure(parameter(root))
        path = root / node / "docker.sock"
    # Resolve no symlink at any level. A stale/unregistered node cannot fall
    # through to /run/docker.sock or an inherited DOCKER_HOST.
    ensure(path.resolve() == path and len(os.fsencode(path)) < 108)
    info = path.lstat()
    ensure(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid())
    return path


class Engine:
    def __init__(self, config, node):
        self.base = config["bridges"]
        self.node = node

    def cmd(self, *args):
        sock = bridge(self.base, self.node)
        return [DOCKER, "--host", "unix://" + str(sock), *args]

    def read(self, *args, timeout=ENGINE_READ_SECONDS, missing=False):
        p = subprocess.run(
            self.cmd(*args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            env=ENV,
            timeout=timeout,
        )
        if missing and p.returncode:
            return None
        ensure(not p.returncode and len(p.stdout) < 1024 * 1024)
        try:
            return p.stdout.decode("utf8").strip()
        except UnicodeError:
            raise EngineError("Invalid Docker response") from None

    def identifier(self):
        raw = self.read("info", "--format", "{{.ID}}|{{.OSType}}|{{.Architecture}}")
        parts = raw.split("|")
        ensure(len(parts) == 3)
        host, system, arch = parts
        ensure(
            ENGINE.fullmatch(host) and system == "linux" and arch in ("x86_64", "amd64")
        )
        return host

    def image(self, source, runtime, progress):
        # A deployment may have both an OCI manifest ID (containerd) and a
        # configuration ID (classic engine). Never select by mutable tag.
        ensure(runtime in ("docker", "kvm") and isinstance(source, dict))
        ids = source.get("ids")
        ensure(valid_image_ids(ids))
        label = "kvm" if runtime == "kvm" else "cluster"

        def present():
            for digest in ids:
                line = self.read(
                    "image",
                    "inspect",
                    "--format",
                    '{{.Id}}|{{.Os}}|{{.Architecture}}|{{index .Config.Labels "vm2api.terminal.'
                    + label
                    + '"}}',
                    digest,
                    missing=True,
                )
                if line is not None:
                    parts = line.split("|")
                    ensure(len(parts) == 4)
                    value, os_name, arch, version = parts
                    ensure(
                        value in ids
                        and (os_name, arch, version) == ("linux", "amd64", "1")
                    )
                    return value
            return None

        already = present()
        if already:
            return already
        progress("首次使用此节点，正在校验并传输槽位镜像")
        archive = Path(source["archive"])
        ensure(parameter(archive))
        fd = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            st = os.fstat(fd)
            ensure(
                stat.S_ISREG(st.st_mode)
                and st.st_uid == os.getuid()
                and not st.st_mode & 0o022
            )
            ensure(
                hashlib.file_digest(stream, "sha256").hexdigest() == source["sha256"]
            )
            stream.seek(0)
            status = subprocess.run(
                self.cmd("image", "load", "--quiet"),
                env=ENV,
                check=False,
                stdin=stream,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1500,
            )
            ensure(status.returncode == 0)
        result = present()
        ensure(result)
        return result


class Guest:
    def __init__(self, root, config, spec):
        self.root, self.config = root, config
        i = spec["id"]
        ensure(slot_id(i))
        self.slot = i
        dest = spec["placement"]
        self.runtime = dest["runtime_type"]
        self.node = dest["node_id"]
        valid = parse_location(self.node, self.runtime, dest.get("machine"))
        ensure(dest.keys() == valid.keys() | {"engine", "uuid"})
        ensure(all(dest[key] == valid[key] for key in valid))
        self.spec = valid.get("machine")
        self.hardware = identity(dest["uuid"])
        self.engine_id = dest["engine"]
        ensure(ENGINE.fullmatch(self.engine_id))
        self.engine = Engine(config, self.node)
        self.tag = hashlib.sha256(spec["key"].encode("ascii")).hexdigest()
        self.name = f"orbit-{i}-{self.tag[:14]}"
        self.volume = self.name + "-data"
        self.target = "/vm" if self.runtime == "kvm" else "/home/slot"
        self.network = "orbit-" + config["namespace"]
        self.proxy_url = fleet.runtime_proxy(spec)
        self.folder = root / "control"
        self.live = self.folder / f"{i}.live"
        self.active = self.folder / f"{i}.active"
        self.stamp = self.folder / f"{i}.volume"
        self.restored_disk = None
        self.cid = None
        self._relay_lock = threading.Lock()
        self._relay_check = None
        self._publication = 0

    def check_host(self):
        ensure(self.engine.identifier() == self.engine_id)

    def _set_cid(self, cid):
        with self._relay_lock:
            self.cid = cid
            self._publication += 1
            self._relay_check = None

    def relay_target(self):
        engine = self.engine
        return (
            self.cid,
            engine,
            self.engine_id,
            engine.node,
            engine.base,
            self._publication,
        )

    def check_relay_host(self, target):
        # Only overlapping cold relays share the probe. Lifecycle checks and
        # PTY attachment still perform their own independent check_host().
        with self._relay_lock:
            ensure(self.relay_target() == target)
            check = self._relay_check
            leader = check is None or check[0] != target
            if leader:
                check = self._relay_check = (target, Future())
        _, done = check
        if leader:
            passed = False
            try:
                self.check_host()
                passed = True
            finally:
                with self._relay_lock:
                    if self._relay_check is check:
                        self._relay_check = None
                # Give waiters only a verdict, never tracebacks or Docker output.
                done.set_result(passed)
        else:
            ensure(done.result(timeout=ENGINE_READ_SECONDS))
        ensure(self.relay_target() == target)

    def current(self):
        cid = self.engine.read(
            "ps",
            "--all",
            "--no-trunc",
            "--filter",
            f"name=^/{self.name}$",
            "--format",
            "{{.ID}}",
        )
        if not cid:
            return None
        ensure(CONTAINER.fullmatch(cid))
        value = self.engine.read(
            "inspect",
            "--type",
            "container",
            "--format",
            '{{.Name}}|{{index .Config.Labels "orbit.owner"}}|'
            '{{range .Mounts}}{{if eq .Destination "'
            + self.target
            + '"}}{{.Name}}{{end}}{{end}}',
            cid,
        )
        ensure(value == f"/{self.name}|{self.tag}|{self.volume}")
        return cid

    def reap(self):
        self.check_host()
        cid = self.current()
        if not cid:
            return
        # Only target a fully matched Orbit name, ownership label, volume and
        # immutable container ID. The named volume survives docker run --rm.
        self.engine.read("stop", "--time", "62", cid, timeout=85, missing=True)
        for _ in range(16):
            if self.current() is None:
                return
            time.sleep(0.15)
        raise EngineError

    def disk_proof(self):
        """Read-only evidence of the original node, volume and no users."""
        self.check_host()
        ensure(fleet.private_text(self.stamp, max_bytes=128) == self.tag)
        # In particular, do not treat a failed inspect as permission to create
        # a volume. Reject remapped local drivers (NFS, bind mounts, etc).
        details = self.engine.read(
            "volume",
            "inspect",
            "--format",
            '{{.Name}}|{{.Driver}}|{{index .Labels "orbit.owner"}}|'
            '{{if .Options}}custom{{else}}plain{{end}}|{{.CreatedAt}}',
            self.volume,
        )
        prefix = f"{self.volume}|local|{self.tag}|plain|"
        ensure(
            details.startswith(prefix)
            and re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                r"(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
                details[len(prefix):],
            )
        )
        ensure(
            self.engine.read(
                "ps", "--all", "--no-trunc", "--filter", f"volume={self.volume}",
                "--format", "{{.ID}}",
            ) == ""
        )
        return hashlib.sha256(
            f"{self.node}|{self.engine_id}|{self.hardware['uuid']}|{details}".encode()
        ).hexdigest()

    def ensure_volume(self):
        if self.restored_disk is not None:
            ensure(self.disk_proof() == self.restored_disk)
            return

        def owner():
            return self.engine.read(
                "volume",
                "inspect",
                "--format",
                '{{.Driver}}|{{index .Labels "orbit.owner"}}',
                self.volume,
                missing=True,
            )

        current = owner()
        if os.path.lexists(self.stamp):
            # A reset node or missing disk must never look like a fresh login.
            ensure(
                fleet.private_text(self.stamp) == self.tag
                and current == "local|" + self.tag
            )
            return
        if current is None:
            self.engine.read(
                "volume",
                "create",
                "--driver",
                "local",
                "--label",
                f"orbit.owner={self.tag}",
                self.volume,
            )
        ensure(owner() == "local|" + self.tag)
        write_private(self.stamp, self.tag)

    def ensure_network(self):
        fmt = (
            '{{.Driver}}|{{index .Options "com.docker.network.bridge.enable_icc"}}|'
            '{{index .Labels "orbit.network"}}'
        )
        expected = f"bridge|false|{self.network}"
        if (
            self.engine.read(
                "network", "inspect", "--format", fmt, self.network, missing=True
            )
            is None
        ):
            self.engine.read(
                "network",
                "create",
                "--driver",
                "bridge",
                "--opt",
                "com.docker.network.bridge.enable_icc=false",
                "--label",
                f"orbit.network={self.network}",
                self.network,
                missing=True,
            )
        ensure(
            self.engine.read("network", "inspect", "--format", fmt, self.network)
            == expected
        )

    def run_args(self, image, mode):
        ensure(DIGEST.fullmatch(image) and mode in fleet.MODES)
        args = [
            "run",
            "--interactive",
            "--rm",
            "--init",
            "--read-only",
            "--pull=never",
            "--name",
            self.name,
            "--hostname",
            "orbit-" + self.slot,
            "--label",
            "orbit.owner=" + self.tag,
            "--label",
            "orbit.slot=" + self.slot,
            "--network",
            "none" if mode == "demo" else self.network,
            "--security-opt",
            "no-new-privileges:true",
            "--cap-drop",
            "ALL",
            "--pids-limit",
            "512",
            "--log-driver",
            "none",
            "--ulimit",
            "core=0:0",
            "--ulimit",
            "nofile=4096:4096",
            "--mount",
            f"type=volume,source={self.volume},target={self.target}",
            "--stop-timeout",
            "62",
        ]
        if self.runtime == "kvm":
            cap = int(self.spec["memory"][:-1]) * 1024
            cpus = self.spec["vcpus"]
            args.extend(
                [
                    "--device",
                    "/dev/kvm:/dev/kvm:rw",
                    "--cap-add",
                    "SETUID",
                    "--cap-add",
                    "SETGID",
                    "--cap-add",
                    "CHOWN",
                    "--cap-add",
                    "KILL",
                    "--tmpfs",
                    "/run:rw,nosuid,nodev,size=128m",
                    "--tmpfs",
                    "/tmp:rw,nosuid,nodev,size=128m",
                ]
            )
            for field, value in {
                **self.hardware,
                "cpus": cpus,
                "ram_mib": cap,
                "disk_gb": self.spec["disk_gb"],
            }.items():
                args.extend(["--env", f"ORBIT_VM_{field.upper()}={value}"])
            limit = cap + 640
        else:
            cpus, limit = 2, 2560
            args.extend(
                [
                    "--user",
                    "32271:32271",
                    "--shm-size",
                    "256m",
                    "--tmpfs",
                    "/tmp:rw,exec,nosuid,nodev,size=768m,mode=1777",
                ]
            )
        args.extend(
            [
                "--memory",
                f"{limit}m",
                "--memory-swap",
                f"{limit}m",
                "--cpus",
                str(cpus),
                *linux_docker_proxy_env(self.proxy_url),
                image,
                mode,
            ]
        )
        if self.runtime == "kvm" and self.restored_disk is not None:
            # This is deliberately a positional argument. A runner predating
            # this guard rejects it instead of silently cloning a new disk.
            args.append("--existing-disk")
        return args

    def launch(self, mode, progress, cancel):
        progress("正在核对目标机器及槽位归属")
        self.check_host()
        if self.restored_disk is None:
            self.reap()
        else:
            ensure(self.current() is None)
        image = self.engine.image(
            self.config["images"][self.runtime], self.runtime, progress
        )
        if cancel.is_set():
            raise EngineError
        self.check_host()
        progress("正在核对节点独立卷与网络")
        if self.restored_disk is None:
            self.ensure_volume()
        if mode != "demo":
            self.ensure_network()
        progress("正在启动 KVM 虚拟机" if self.runtime == "kvm" else "正在启动节点容器")
        # For restored guests, leave no slow image or network setup between
        # the final read-only disk check and docker run.
        if self.restored_disk is not None:
            self.ensure_volume()
            ensure(not cancel.is_set())
        return subprocess.Popen(
            self.engine.cmd(*self.run_args(image, mode)),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            bufsize=0,
            env=ENV,
        )

    def publish(self):
        self.check_host()
        cid = self.current()
        ensure(cid)
        if self.runtime == "kvm":
            raw = self.engine.read("exec", cid, BINARY, "verify", timeout=30)
            verify_kvm(raw, self.hardware)
        # Keep the candidate private until every check and the atomic write
        # has succeeded. Failed attestation must not even expose a relay ID.
        write_private(self.live, json.dumps([self.tag, cid]))
        self._set_cid(cid)

    def unpublish(self):
        self._set_cid(None)
        write_private(self.live, "")


class RelayHTTP(http.client.HTTPConnection):
    """Single-generation, full duplex channel; no host listener or guest port."""

    def __init__(self, guest):
        super().__init__("127.0.0.1", 8787, timeout=guest_http.CONNECT_SECONDS)
        self.auto_open = False
        self.guest = guest
        self.target = guest.relay_target()
        self.cid, self.engine = self.target[:2]
        self.proc = None

    def connect(self, *, prewarm=None):
        ensure(self.cid and CONTAINER.fullmatch(self.cid))
        self.guest.check_relay_host(self.target)
        cmd = self.engine.cmd("exec", "-i", self.cid, BINARY, "relay")
        parent, child = socket.socketpair()
        try:
            with child:
                ensure(self.guest.relay_target() == self.target)
                if prewarm is not None:
                    ensure(prewarm())
                self.proc = subprocess.Popen(
                    cmd,
                    env=ENV,
                    stdin=child,
                    stdout=child,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    start_new_session=True,
                )
            parent.settimeout(35)
            ensure(self.guest.relay_target() == self.target)
            self.sock = parent
        except BaseException:
            parent.close()
            self.close()
            raise

    def close(self):
        try:
            super().close()
        finally:
            proc, self.proc = self.proc, None
            if proc is not None:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    try:
                        proc.wait(timeout=0.35)
                    except subprocess.TimeoutExpired:
                        fleet.terminate_group(proc)


class RelayPool(guest_http.GuestPool):
    # The SSH exec fallback has a small per-node budget for long streams.
    # Allow at most one open relay per remote node to exceed the old window.
    _extended = weakref.WeakValueDictionary()
    _extended_lock = threading.Lock()
    _parallel = weakref.WeakSet()

    def __init__(self, guest, process, since, *, parallel=False):
        target = self.target = guest.relay_target()
        super().__init__(
            8787,
            process,
            since,
            lambda p: guest.relay_target() != target or fleet.exited(p),
        )
        self.guest = guest
        self._parallel_enabled = parallel
        self._primed = False
        if guest.runtime == "kvm":
            self.short_get_wait = 0.2
        if self._parallel_enabled:
            # Do not multiply idle docker exec sessions by the number of
            # guests on a node. A second pool sheds its sibling's spares.
            with self._extended_lock:
                siblings = self._siblings()
                self._parallel.add(self)
            for sibling in siblings:
                if sibling.guest.runtime == "kvm":
                    sibling._shed_spares()

    def _siblings(self):
        return [
            pool
            for pool in self._parallel
            if pool is not self and pool.guest.node == self.guest.node
        ]

    def _single_pool(self):
        if not self._parallel_enabled or self.guest.runtime != "kvm" or self._closed:
            return False
        with self._extended_lock:
            return not self._siblings()

    def close(self):
        super().close()
        if self._parallel_enabled:
            with self._extended_lock:
                self._parallel.discard(self)

    def _shared_idle_seconds(self, last_idle_seconds):
        # The 615s acknowledgement grants a 600s single lease. Its siblings
        # get at most 120s and only on a node with one opted-in KVM pool.
        if last_idle_seconds == 600 and self._single_pool():
            return 120
        return super()._shared_idle_seconds(last_idle_seconds)

    def prime(self, reply, key, stopping):
        # Called before the pool is exposed. Only a fully consumed, verified
        # startup GET can authorize the optional burst, once per generation.
        with self._lock:
            if self._primed or not self._single_pool() or len(self._idle) != 1:
                return
            if reply.status != 200 or reply.headers.get_all("Keep-Alive") != [
                "timeout=615"
            ]:
                return
            self._primed = True

        def enabled():
            return (
                not (stopping.is_set() or self._abandon_prewarm) and self._single_pool()
            )

        def finished():
            with self._available:
                self._preparing -= 1
                self._available.notify_all()

        def open_spare():
            try:
                probe()
            finally:
                finished()

        def probe():
            with contextlib.suppress(
                OSError,
                ValueError,
                http.client.HTTPException,
                subprocess.SubprocessError,
                RecursionError,
            ):
                with self._exchange(
                    "GET", "/v1/models", None, {"x-api-key": key}, 3, prewarm=enabled
                ) as r:
                    ensure(
                        r.status == 200
                        and r.headers.get_all("Keep-Alive") == ["timeout=615"]
                    )
                    data = json.loads(r.read(16384))
                    ensure(isinstance(data, dict) and data.get("data"))
                    ensure(enabled())

        # The catalogue is local. No inference, periodic probe or retry.
        # Never hold readiness or shutdown hostage to an optional host check.
        for _ in range(guest_http.MAX_IDLE - 1):
            if not enabled():
                break
            with self._available:
                self._preparing += 1
            try:
                threading.Thread(target=open_spare, daemon=True).start()
            except RuntimeError:
                # A worker at its thread limit still has a usable relay.
                finished()
                break

    def _request_headers(self, headers):
        if self.guest.runtime == "kvm":
            # Keep the original offer for guests which only understand 120s.
            # The extra header is internal to the authenticated KVM channel.
            return {
                **headers,
                "X-Orbit-Keepalive": "120",
                "X-Orbit-Relay-Idle": "600",
            }
        return headers

    def _last_idle_seconds(self, conn, response):
        if self.guest.runtime != "kvm":
            return super()._last_idle_seconds(conn, response)
        # A cold KVM relay verifies the daemon and starts docker exec. Give
        # only this completed response the longer lease the guest confirmed.
        # Older guests still enforce a 30-second read timeout.
        if 200 <= response.status < 300:
            ack = response.headers.get_all("Keep-Alive", [])
            if ack == ["timeout=615"]:
                return self._extended_idle(conn)
            if ack == ["timeout=135"]:
                return 120
        return 20

    def _extended_idle(self, conn):
        if self.guest.node == "local":
            return 600
        with self._extended_lock:
            current = self._extended.get(self.guest.node)
            if (
                current is not None
                and current.sock is not None
                and current.guest is not self.guest
            ):
                return 120
            # Within a pool, only the newest parked connection gets extra time.
            self._extended[self.guest.node] = conn
            return 600

    def _connection(self):
        conn = RelayHTTP(self.guest)
        if conn.target != self.target:
            raise http.client.NotConnected()
        return conn


def live_guest(root, instance):
    ensure(slot_id(instance) and parameter(root))
    config = json.loads(private_text(root / "cluster.json"))
    entries = json.loads(private_text(root / "control" / "slots.json"))
    entry = next(s for s in entries if s["id"] == instance)
    guest = Guest(root, config, entry)
    marker = private_text(guest.live)
    ensure(marker)
    tag, cid = json.loads(marker)
    ensure(tag == guest.tag and isinstance(cid, str) and CONTAINER.fullmatch(cid))
    guest.check_host()
    ensure(guest.current() == cid and private_text(guest.live) == marker)
    guest._set_cid(cid)
    return guest


def attach(root, instance):
    try:
        guest = live_guest(root, instance)
        lease = secrets.token_hex(16)
        # The Rust supervisor remains the parent's direct child. The parent
        # releases precisely this lease even if the local CLI dies by SIGKILL.
        path = root / "control" / f"pty-{os.getppid()}"
        write_private(path, json.dumps([instance, guest.cid, lease]))
        command = guest.engine.cmd(
            "exec", "-it", "-e", "ORBIT_PTY_LEASE=" + lease, guest.cid, BINARY, "attach"
        )
        os.execve(command[0], command, ENV)
    except (
        Invalid,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        StopIteration,
        subprocess.SubprocessError,
    ):
        raise SystemExit("无法打开远端终端，请核对目标节点。") from None


def release_pty(root, instance, pid):
    path = root / "control" / f"pty-{pid}"
    try:
        identity_in_file, cid, lease = json.loads(private_text(path))
        ensure(instance == identity_in_file and re.fullmatch("[a-f0-9]{32}", lease))
        guest = live_guest(root, instance)
        ensure(guest.cid == cid)
        guest.engine.read(
            "exec", "-e", "ORBIT_PTY_LEASE=" + lease, cid, BINARY, "detach", timeout=10
        )
    except (
        Invalid,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        StopIteration,
        subprocess.SubprocessError,
    ):
        pass
    finally:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
