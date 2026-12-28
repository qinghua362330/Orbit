"""Loopback-only Linux worker for the same vm2api panel and key gateway as Lima."""

import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet
import guest_http
import linux_docker
import offline
import vm
import worker
from fleet import Invalid, private_directory, private_text, write_private
from slot.official import CLI_PLATFORM


class UnixHTTP(http.client.HTTPConnection):
    """Never pass a guest key to a re-bound socket or an unrelated local daemon."""

    def __init__(self, path):
        super().__init__("localhost", timeout=guest_http.CONNECT_SECONDS)
        self.path = path
        self.auto_open = False

    def endpoint(self):
        st = self.path.lstat()
        if (
            not stat.S_ISSOCK(st.st_mode)
            or st.st_uid != linux_docker.GUEST
            or stat.S_IMODE(st.st_mode) != 0o600
        ):
            raise OSError("Invalid slot endpoint")
        return st.st_dev, st.st_ino

    def connect(self):
        before = self.endpoint()
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(str(self.path))
            if self.endpoint() != before:
                raise OSError("Replaced slot endpoint")
            if sys.platform == "linux":
                peer = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                _, uid, gid = struct.unpack("3i", peer)
                if uid != linux_docker.GUEST or gid != linux_docker.GUEST_GROUP:
                    raise OSError("Unexpected slot peer")
        except BaseException:
            sock.close()
            raise
        self.sock = sock


class UnixPool(guest_http.GuestPool):
    def __init__(self, path, process, since):
        # The only TCP listener is inside the guest network namespace. The
        # parent connection factory is replaced; this port is never dialled.
        super().__init__(8787, process, since, fleet.exited)
        self.path = path

    def _connection(self):
        return UnixHTTP(self.path)


class DockerMachine(fleet.Machine):
    def __init__(self, spec, installer, directory):
        super().__init__(spec, installer, directory)
        self.container = linux_docker.Container.from_spec(directory.parent, spec)
        self.port = 8787

    def public(self):
        with self.lock:
            return {
                **super().public(),
                "platform": "docker",
                "can_delete": self.state == "stopped" and not self.active,
            }

    def _new_pool(self):
        return UnixPool(self.container.sock, self.process, self.since)

    def start(self, upstream=None):
        with self.lock:
            if self.closed or self.state not in ("stopped", "error"):
                raise Invalid(409, "槽位已关闭、已启动或正在切换状态。")
            fleet.key_for(self.spec["mode"], upstream)
            # Persist intent but never an upstream key. After a service restart
            # DeepSeek needs explicit input; it cannot fall back to native mode.
            value = self.container.tag if self.spec["mode"] != "deepseek" else "-"
            write_private(self.container.active, value)
            super().start(upstream)

    def _launch(self):
        self.detail = "正在启动独立容器"
        proc = self.container.launch(
            self.spec["mode"], fleet.runtime_proxy(self.spec)
        )
        self.owns_vm = True
        return proc

    def _connected(self):
        self.container.publish()
        # No user message or account query. Verify the guest key and socket
        # before accepting requests or issuing a browser PTY ticket.
        with contextlib.closing(UnixHTTP(self.container.sock)) as conn:
            try:
                conn.connect()
                conn.request(
                    "GET", "/v1/models", headers={"x-api-key": self.spec["key"]}
                )
                with conn.getresponse() as res:
                    if res.status != 200 or not json.loads(res.read(8192)).get("data"):
                        raise OSError("Empty guest model list")
            except http.client.HTTPException as exc:
                raise OSError("Cannot reach guest") from exc

    def _snapshot(self):
        with contextlib.closing(UnixHTTP(self.container.sock)) as conn:
            conn.connect()
            report = offline.capture_response(conn, self.spec["key"])
        write_private(self.snapshot, json.dumps(report))

    def stop(self, poweroff=True, *, shutdown=False):
        with self.lock:
            if not shutdown and not self.closed:
                if self.active:
                    raise Invalid(409, "请先结束正在运行的请求和终端连接。")
                write_private(self.container.active, "-")
            super().stop(poweroff, shutdown=shutdown)

    def _stop(self, thread, poweroff, owned_only):
        with self.idle:
            # A confirmed user stop is already idle. Bound the drain on a
            # service restart in case an abandoned interactive PTY is open.
            self.idle.wait_for(lambda: not self.active, timeout=15)
            self.detail = "正在关闭容器"
            ready = self.process is not None and self.since is not None
        if ready:
            with contextlib.suppress(
                OSError,
                ValueError,
                KeyError,
                TypeError,
                http.client.HTTPException,
                RecursionError,
            ):
                self._snapshot()
        self.stopping.set()
        if thread:
            thread.join()
        ok = False
        try:
            self.container.reap()
            ok = True
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        with self.lock:
            self.owns_vm = not ok
            self.state = "stopped" if ok else "error"
            self.detail = "容器已停止" if ok else "容器关闭失败，请核对 Docker 状态。"
            self.since = None

    def recover(self):
        marker = self.container.active
        if (
            self.spec["mode"] != "deepseek"
            and os.path.lexists(marker)
            and private_text(marker) == self.container.tag
        ):
            self.start()
        elif os.path.lexists(marker) and self.container.restored_disk is None:
            try:
                self.container.reap()
            except (OSError, ValueError, subprocess.SubprocessError):
                self.state = "error"
                self.detail = "旧容器退出状态未知，请核对 Docker 状态。"


_HASH = re.compile(r"[a-f0-9]{64}")
_REVISION = re.compile(r"[a-f0-9]{32}")
_MARKER_ERROR = "回收记录不完整，请先核对原始记录和节点。"
_SPEC_FIELDS = {
    "id",
    "key",
    "mode",
    "name",
    "placement",
    "restored_revision",
    "proxy_id",
    "proxy_url",
    "proxy_expect",
}


def _check(value):
    if not value:
        raise Invalid(503, _MARKER_ERROR)


def _identity(value):
    return isinstance(value, str) and value != "slot1" and fleet.ID.fullmatch(value)


def _sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _checksum(data):
    # An integrity check against truncated/edited JSON, not an ownership proof.
    # Key ownership comes from the authenticated gateway's binding.
    payload = {k: v for k, v in data.items() if k != "checksum"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


class DockerFleet(fleet.Fleet):
    """An append-only retirement record prevents reuse, even after a crash."""

    def __init__(self, root, *, reserve_native=False):
        if not linux_docker.parameter(root):
            raise ValueError("SLOT_VM_HOME must be a private absolute directory")
        self.reserve_native = reserve_native
        private_directory(root)
        private_directory(root / "vm")
        self.retired = root / "retired"
        private_directory(self.retired)
        super().__init__(root / "control")
        for identity, machine in list(self.machines.items()):
            # The retirement marker commits before the registry rewrite.
            if os.path.lexists(self._marker(identity)):
                self.machines.pop(identity)
            elif (
                reserve_native
                and identity == "slot"
                and machine.spec["mode"] != "native"
            ):
                raise Invalid(500, "预留的原生槽位编号已被占用。")
            else:
                self._restore_guard(machine)

    def _machine(self, spec):
        return DockerMachine(spec, self.installer, self.directory)

    def _marker(self, identity):
        return self.retired / (identity + ".json")

    def _archive(self, identity):
        return self.retired / (identity + ".archive")

    def _placement(self, spec):
        _check("placement" not in spec)
        return "docker", None

    def _checked_spec(self, spec, identity):
        _check(
            isinstance(spec, dict)
            and spec.keys() <= _SPEC_FIELDS
            and _identity(identity)
            and spec.get("id") == identity
            and spec.get("mode") in fleet.MODES
            and isinstance(spec.get("name"), str)
            and spec["name"].isprintable()
            and spec["name"] == spec["name"].strip()
            and 1 <= len(spec["name"]) <= 36
            and isinstance(spec.get("key"), str)
            and fleet.LOCAL_KEY.fullmatch(spec["key"])
            and fleet.valid_binding(spec)
            and ("proxy_expect" not in spec or "proxy_id" in spec)
            and (
                "restored_revision" not in spec
                or (
                    isinstance(spec["restored_revision"], str)
                    and _REVISION.fullmatch(spec["restored_revision"])
                )
            )
        )
        return self._placement(spec)

    def _read_marker(self, identity, revision=None):
        """Strictly parse the private record without contacting any machine."""
        _check(_identity(identity))
        self._check_directory(self.retired)
        path = self._marker(identity)
        if revision is not None:
            _check(isinstance(revision, str) and _REVISION.fullmatch(revision))
            archive = self._archive(identity)
            self._check_directory(archive)
            path = archive / (revision + ".json")
        try:
            entry = json.loads(
                private_text(path, max_bytes=16384), object_pairs_hook=fleet.unique_fields
            )
            legacy = {"spec", "retired_ms"}
            _check(isinstance(entry, dict))
            if entry.keys() != legacy:
                _check(
                    entry.keys() == legacy | {"binding", "revision", "disk", "checksum"}
                    and _HASH.fullmatch(entry["binding"])
                    and _HASH.fullmatch(entry["disk"])
                    and _REVISION.fullmatch(entry["revision"])
                    and entry["checksum"] == _checksum(entry)
                )
            _check(revision is None or entry.get("revision") == revision)
            _check(
                type(entry["retired_ms"]) is int
                and 0 < entry["retired_ms"] < 2**53
            )
            engine, node = self._checked_spec(entry["spec"], identity)
            return entry, engine, node
        except (
            Invalid,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            RecursionError,
        ):
            raise Invalid(503, _MARKER_ERROR) from None

    @staticmethod
    def _check_directory(path):
        try:
            st = path.lstat()
        except OSError:
            raise Invalid(503, _MARKER_ERROR) from None
        _check(
            stat.S_ISDIR(st.st_mode)
            and st.st_uid == os.getuid()
            and not st.st_mode & 0o077
        )

    def _history(self, spec, disk=None):
        """Never let an unknown archive entry silently disappear from inventory."""
        identity = spec["id"]
        revision = spec.get("restored_revision")
        archive = self._archive(identity)
        if revision is None and not os.path.lexists(archive):
            return None
        self._check_directory(archive)
        entries = set(archive.iterdir())
        # The first restoration can leave an empty directory before the
        # registry commit. All other entries must form one immutable chain.
        while revision is not None:
            _check(isinstance(revision, str) and _REVISION.fullmatch(revision))
            path = archive / (revision + ".json")
            _check(path in entries)
            entries.remove(path)
            record, _, _ = self._read_marker(identity, revision)
            # A subsequent, intentional proxy change is allowed. The guest
            # key, placement, disk and runtime are immutable for this slot.
            for field in ("id", "key", "mode", "placement"):
                _check(spec.get(field) == record["spec"].get(field))
            if disk is not None:
                _check(disk == record["disk"])
            disk = record["disk"]
            revision = record["spec"].get("restored_revision")
        _check(not entries)
        return disk

    def _restore_guard(self, machine):
        spec = machine.spec
        identity = spec["id"]
        if "restored_revision" not in spec:
            _check(not os.path.lexists(self._archive(identity)))
            return
        _check(spec["restored_revision"] is not None)
        machine.container.restored_disk = self._history(spec)

    def trash(self):
        rows = []
        with self.lock:
            try:
                self._check_directory(self.retired)
                for machine in self.machines.values():
                    if "restored_revision" in machine.spec:
                        self._history(machine.spec, machine.container.restored_disk)
                for path in self.retired.iterdir():
                    identity = path.stem
                    _check(_identity(identity))
                    if path.suffix == ".archive":
                        self._check_directory(path)
                        _check(
                            (
                                identity in self.machines
                                and "restored_revision" in self.machines[identity].spec
                            )
                            or os.path.lexists(self._marker(identity))
                        )
                        continue
                    _check(path.suffix == ".json" and identity not in self.machines)
                    entry, engine, node = self._read_marker(identity)
                    spec = entry["spec"]
                    self._history(spec, entry.get("disk"))
                    proxy = spec.get("proxy_url")
                    rows.append(
                        {
                            "id": identity,
                            "name": spec["name"],
                            "mode": spec["mode"],
                            "engine": engine,
                            "node_id": node,
                            "retired_ms": entry["retired_ms"],
                            "revision": entry.get("revision"),
                            "binding": entry.get("binding"),
                            "proxy_id": spec.get("proxy_id"),
                            "proxy_sha256": hashlib.sha256(proxy.encode()).hexdigest()
                            if proxy is not None else None,
                        }
                    )
            except OSError:
                raise Invalid(503, _MARKER_ERROR) from None
        return rows

    def _available(self, identity, mode):
        if self.reserve_native and identity == "slot" and mode != "native":
            return False
        return (
            not os.path.lexists(self._marker(identity))
            and not os.path.lexists(self._archive(identity))
            and not any(
                os.path.lexists(self.directory / (identity + suffix))
                for suffix in (".active", ".live", ".volume")
            )
            and super()._available(identity, mode)
        )

    def recover(self):
        for machine in self.machines.values():
            machine.recover()

    def _idle(self, machine):
        self._check_directory(self.retired)
        self._check_directory(self.directory)
        identity = machine.spec["id"]
        if (
            self.closed
            or self.machines.get(identity) is not machine
            or machine.closed
            or machine.state != "stopped"
            or machine.process is not None
            or machine.active
            or machine.owns_vm
            or os.path.lexists(self._marker(identity))
        ):
            raise Invalid(409, "请先停止槽位并结束全部连接。")

    @staticmethod
    def _stopped(machine):
        try:
            if private_text(machine.container.active, max_bytes=128) == "-":
                return
        except (OSError, ValueError, Invalid):
            pass
        raise Invalid(409, "未确认原槽位已明确停止。")

    def _disk(self, machine):
        self._stopped(machine)
        try:
            disk = machine.container.disk_proof()
            current = machine.container.current()
        except (OSError, ValueError, Invalid, subprocess.SubprocessError):
            raise Invalid(503, "无法确认原节点和原磁盘，未更改槽位。") from None
        if current is not None:
            raise Invalid(409, "原槽位仍被占用。")
        if machine.container.restored_disk not in (None, disk):
            raise Invalid(409, "原槽位磁盘已变更。")
        return disk

    @staticmethod
    def _before_commit(deadline):
        # A remote read can outlive the gateway's database transaction.
        # Do not begin writing on the strength of an expired key check.
        if deadline is None or time.monotonic() >= deadline:
            raise Invalid(409, "核对已超时，请刷新再确认。")

    def retire(self, machine, *, binding=None, deadline=None):
        identity = machine.spec["id"]
        if binding is not None and (
            not isinstance(binding, str) or not _HASH.fullmatch(binding)
        ):
            raise Invalid(400, "无效的槽位归属。")
        with self.lock, machine.lock:
            self._idle(machine)
            spec = machine.spec
            self._checked_spec(spec, identity)
        # Do not hold the fleet lock during a remote Docker inspection.
        if binding is not None:
            disk = self._disk(machine)
        elif machine.container.current() is not None:
            raise Invalid(409, "请先停止槽位并结束全部连接。")
        with self.lock, machine.lock:
            self._idle(machine)
            if machine.spec != spec:
                raise Invalid(409, "槽位已变更，请刷新后重试。")
            self._registry_matches()
            self._history(spec, machine.container.restored_disk)
            record = {"spec": spec, "retired_ms": int(time.time() * 1000)}
            if binding is not None:
                self._stopped(machine)
                record.update(binding=binding, disk=disk, revision=secrets.token_hex(16))
                record["checksum"] = _checksum(record)
            # Keep HOME, snapshots, management data and keys in place. The
            # marker wins over any older registry file left by a crash.
            if binding is not None:
                self._before_commit(deadline)
            write_private(self._marker(identity), json.dumps(record, ensure_ascii=False))
            machine.closed = True
            self.machines.pop(identity)
            self.committed.pop(identity, None)
            _sync(self.retired)
            with contextlib.suppress(OSError):
                write_private(
                    self.file,
                    json.dumps(
                        [m.spec for m in self.machines.values()], ensure_ascii=False
                    ),
                )
            return {"deleted": identity, "recoverable": True}

    def _candidate(self, identity, revision, binding):
        self._check_directory(self.directory)
        marker = self._marker(identity)
        if (
            self.closed
            or identity in self.machines
            or identity in self.pending
            or identity in self.committed
            or not os.path.lexists(marker)
        ):
            raise Invalid(409, "槽位已变更，请刷新后重试。")
        entry, _, _ = self._read_marker(identity)
        if (
            entry.get("revision") != revision
            or not secrets.compare_digest(entry["binding"], binding)
        ):
            raise Invalid(409, "回收记录或密钥归属不匹配。")
        spec = entry["spec"]
        self._history(spec, entry["disk"])
        if self.reserve_native and identity == "slot" and spec["mode"] != "native":
            raise Invalid(409, "原编号现已预留。")
        others = [*self.machines.values(), *(m for m, _ in self.pending.values())]
        if len(others) >= 9999 or any(
            m.spec["name"] == spec["name"] or m.spec["key"] == spec["key"]
            for m in others
        ):
            raise Invalid(409, "原名称或槽位身份已被占用。")
        return entry

    def _registry_matches(self):
        # A previous interrupted operation can leave a hidden row in slots.json,
        # but must never cause an unrelated registration to be overwritten.
        try:
            rows = json.loads(
                private_text(self.file, max_bytes=4_000_000),
                object_pairs_hook=fleet.unique_fields,
            )
            _check(isinstance(rows, list))
            seen = set()
            for row in rows:
                identity = row["id"]
                _check(_identity(identity) and identity not in seen)
                seen.add(identity)
                if identity in self.machines:
                    _check(row == self.machines[identity].spec)
                else:
                    pending, _, _ = self._read_marker(identity)
                    _check(
                        row == pending["spec"]
                        or (
                            "revision" in pending
                            and row == {
                                **pending["spec"],
                                "restored_revision": pending["revision"],
                            }
                        )
                    )
            _check(self.machines.keys() <= seen)
        except (KeyError, TypeError, ValueError, OSError, Invalid, RecursionError):
            raise Invalid(503, "槽位登记与原记录不一致。") from None

    def restore(self, identity, *, revision, binding, deadline):
        if (
            not _identity(identity)
            or not isinstance(revision, str)
            or not _REVISION.fullmatch(revision)
            or not isinstance(binding, str)
            or not _HASH.fullmatch(binding)
        ):
            raise Invalid(400, "恢复参数无效。")
        with self.lock:
            entry = self._candidate(identity, revision, binding)
            m = self._machine({**entry["spec"], "restored_revision": revision})
        if self._disk(m) != entry["disk"]:
            raise Invalid(409, "原槽位磁盘已变更。")
        with self.lock:
            _check(self._candidate(identity, revision, binding) == entry)
            self._stopped(m)
            self._registry_matches()
            self._before_commit(deadline)
            archive = self._archive(identity)
            private_directory(archive)
            target = archive / (revision + ".json")
            _check(not os.path.lexists(target))
            _sync(self.retired)
            # Before the rename, the active marker masks even a durable new
            # registry. After it, this exact revision protects every restart.
            specs = [machine.spec for machine in self.machines.values()] + [m.spec]
            payload = json.dumps(specs, ensure_ascii=False)
            _check(len(payload.encode()) <= 4_000_000)
            self._before_commit(deadline)
            write_private(self.file, payload)
            _sync(self.directory)
            self._before_commit(deadline)
            os.rename(self._marker(identity), target)
            m.container.restored_disk = entry["disk"]
            self.machines[identity] = m
            # Hold the fleet lock through both directory flushes. Once the
            # rename succeeds, even a failed flush must not let another save
            # omit this registration from slots.json.
            _sync(archive)
            _sync(self.retired)
            return {"restored": identity, "state": "stopped"}


def worker_token():
    source = os.environ.get("VM2API_TERMINAL_SECRET_FILE")
    if source:
        value = private_text(Path(source)).removesuffix("\n")
    else:
        value = os.environ.pop("VM2API_TERMINAL_SECRET", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", value):
        raise ValueError("Missing private worker secret")
    return value


def main():
    if sys.platform != "linux" or CLI_PLATFORM != "linux-x64" or os.getuid() != 0:
        raise SystemExit("Use the Linux x86_64 host service")
    os.umask(0o077)
    root = Path(os.environ["SLOT_VM_HOME"])
    if not linux_docker.parameter(root) or root != vm.STATE or root == Path("/"):
        raise SystemExit("Invalid SLOT_VM_HOME")
    port = int(os.environ["VM2API_TERMINAL_PORT"])
    if not 1024 <= port <= 65535:
        raise SystemExit("Invalid private worker port")
    token = worker_token()
    reserve = os.environ.get("SLOT_RESERVE_NATIVE", "0")
    if reserve not in ("0", "1"):
        raise SystemExit("Invalid SLOT_RESERVE_NATIVE")
    private_directory(root)
    fd = os.open(
        root / "worker.lock",
        os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        registry = DockerFleet(root, reserve_native=reserve == "1")
        with worker.Server(registry, port) as server:
            server.token = token
            shutdown = threading.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: shutdown.set())
            registry.recover()
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            try:
                while serving.is_alive() and not shutdown.wait(1):
                    pass
            finally:
                if serving.is_alive():
                    server.shutdown()
                serving.join()
                registry.close()
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
