"""Loopback-only Linux worker for the same vm2api panel and key gateway as Lima."""

import contextlib
import fcntl
import http.client
import json
import os
import re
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
        elif os.path.lexists(marker):
            try:
                self.container.reap()
            except (OSError, ValueError, subprocess.SubprocessError):
                self.state = "error"
                self.detail = "旧容器退出状态未知，请核对 Docker 状态。"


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

    def _machine(self, spec):
        return DockerMachine(spec, self.installer, self.directory)

    def _marker(self, identity):
        return self.retired / (identity + ".json")

    def _available(self, identity, mode):
        if self.reserve_native and identity == "slot" and mode != "native":
            return False
        return not os.path.lexists(self._marker(identity)) and super()._available(
            identity, mode
        )

    def recover(self):
        for machine in self.machines.values():
            machine.recover()

    def retire(self, machine):
        identity = machine.spec["id"]
        with self.lock, machine.lock:
            if (
                self.closed
                or self.machines.get(identity) is not machine
                or machine.closed
                or machine.state != "stopped"
                or machine.process is not None
                or machine.active
                or machine.owns_vm
                or machine.container.current() is not None
            ):
                raise Invalid(409, "请先停止槽位并结束全部连接。")
            marker = self._marker(identity)
            if os.path.lexists(marker):
                raise Invalid(409, "槽位已移除。")
            # Recovery is manual. Keep its private HOME, snapshot and machine
            # definition in place. Do not revoke, regenerate or reuse a key.
            write_private(
                marker,
                json.dumps(
                    {"spec": machine.spec, "retired_ms": int(time.time() * 1000)},
                    ensure_ascii=False,
                ),
            )
            machine.closed = True
            self.machines.pop(identity)
            self.committed.pop(identity, None)
            with contextlib.suppress(OSError):
                write_private(
                    self.file,
                    json.dumps(
                        [m.spec for m in self.machines.values()], ensure_ascii=False
                    ),
                )
            return {"deleted": identity, "recoverable": True}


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
