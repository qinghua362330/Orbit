"""Additional Orbit worker for arbitrary registered nodes and hardware KVM."""

import contextlib
import fcntl
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cluster_engine as ce
import fleet
import linux_docker
import linux_worker
import offline
import vm
import worker
from fleet import Invalid, private_text, write_private
from slot.official import CLI_PLATFORM


def configuration(root):
    cfg = json.loads(private_text(root / "cluster.json"))
    if (
        not isinstance(cfg, dict)
        or not isinstance(cfg.get("namespace"), str)
        or not re.fullmatch("[a-f0-9]{16}", cfg["namespace"])
        or not isinstance(cfg.get("bridges"), str)
        or not linux_docker.parameter(Path(cfg["bridges"]))
        or not isinstance(cfg.get("images"), dict)
        or set(cfg["images"]) != {"docker", "kvm"}
    ):
        raise ValueError("Invalid Orbit cluster settings")
    for image in cfg["images"].values():
        if (
            not isinstance(image, dict)
            or not ce.valid_image_ids(image.get("ids"))
            or not isinstance(image.get("archive"), str)
            or not linux_docker.parameter(Path(image["archive"]))
            or not isinstance(image.get("sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", image["sha256"])
        ):
            raise ValueError("Invalid deployment image metadata")
    return cfg


def _error_detail(kvm, stage):
    if stage == "host":
        return "目标节点未连接或 Docker 身份改变。请在集群中核对原节点后重试。"
    if stage == "image":
        return "目标节点未能载入终端镜像，请检查节点连接、磁盘和镜像校验结果。"
    if stage == "volume":
        return "目标节点的独立卷、归属或网络检查失败。未替换原有数据。"
    if kvm:
        return "KVM 来宾未就绪，请检查 /dev/kvm、节点资源、独立磁盘和私有通信。"
    return "未能连接所选机器上的 Docker 终端，请检查节点状态和资源。"


class ClusterMachine(fleet.Machine):
    def __init__(self, spec, installer, directory, cfg):
        super().__init__(spec, installer, directory)
        self.container = ce.Guest(directory.parent, cfg, spec)
        self.port = 8787
        self.kvm = self.container.runtime == "kvm"
        self.enabled = False
        self.stage = "host"
        self.connected_once = False
        self.generation = 0

    def public(self):
        with self.lock:
            details = {
                **super().public(),
                "platform": self.container.runtime,
                "node_id": self.container.node,
                "can_delete": self.state == "stopped"
                and not self.active
                and not self.owns_vm,
            }
            if self.kvm:
                details["machine"] = dict(self.container.spec)
                details["kvm_enabled"] = self.state == "ready" and self.enabled
            return details

    def _new_pool(self):
        return ce.RelayPool(
            self.container,
            self.process,
            self.since,
            parallel=os.environ.get("ORBIT_KVM_PARALLEL_RELAYS") == "1",
        )

    def start(self, upstream=None):
        with self.lock:
            if self.closed or self.state not in ("stopped", "error"):
                raise Invalid(409, "请先结束槽位当前操作。")
            fleet.key_for(self.spec["mode"], upstream)
            # A stopped machine can be rebound to a different relay under the
            # same proxy ID. Use the same current spec as the guest control pipe.
            self.container.proxy_url = fleet.runtime_proxy(self.spec)
            self.container.unpublish()
            self.generation += 1
            write_private(
                self.container.active,
                "-" if self.spec["mode"] == "deepseek" else self.container.tag,
            )
            self.enabled = False
            self.connected_once = False
            self.stage = "host"
            super().start(upstream)

    def _progress(self, message):
        with self.lock:
            if self.stopping.is_set():
                raise ce.EngineError
            self.detail = message
            if "镜像" in message:
                self.stage = "image"
            elif "独立卷" in message:
                self.stage = "volume"
            elif "启动" in message:
                self.stage = "boot"

    def _launch(self):
        # On restart SSH links can appear after the control server. Wait for
        # this exact node without falling back to another registry or host.
        for attempt in range(26):
            try:
                self.container.check_host()
                break
            except (OSError, subprocess.SubprocessError, ValueError):
                if attempt == 25 or self.stopping.wait(1):
                    raise ce.EngineError from None
                self._progress("等待目标节点的 SSH 连接")
        self.owns_vm = True
        return self.container.launch(self.spec["mode"], self._progress, self.stopping)

    def _boot_line(self, line):
        if line == b"@orbit:kvm-enabled":
            ce.ensure(self.kvm and not self.enabled)
            self.enabled = True
            self._progress("硬件加速已确认，等待来宾系统启动")
        if line == b"@slot:config":
            ce.ensure(self.kvm == self.enabled)
            # Cross-check guest DMI, QMP and the mounted disk before releasing
            # any local control credential or a user-supplied upstream key.
            self.container.publish()

    def _connected(self):
        ce.ensure(self.container.cid)
        if self.kvm:
            # Keep the already verified startup channel for the first request.
            # Never probe with a model turn or retry a failed POST.
            pool = self._new_pool()
            try:
                with pool.response(
                    "GET",
                    "/v1/models",
                    None,
                    {"x-api-key": self.spec["key"]},
                    control_timeout=35,
                ) as r:
                    ce.ensure(r.status == 200 and json.loads(r.read(16384)).get("data"))
                pool.prime(r, self.spec["key"], self.stopping)
            except BaseException:
                pool.close()
                raise
            self.connected_once = True
            return pool
        with contextlib.closing(ce.RelayHTTP(self.container)) as c:
            c.connect()
            c.request("GET", "/v1/models", headers={"x-api-key": self.spec["key"]})
            with c.getresponse() as r:
                ce.ensure(r.status == 200 and json.loads(r.read(16384)).get("data"))
        self.connected_once = True

    def _snapshot(self):
        with contextlib.closing(ce.RelayHTTP(self.container)) as c:
            c.connect()
            report = offline.capture_response(c, self.spec["key"])
        write_private(self.snapshot, json.dumps(report))

    def _boot_error(self):
        if self.connected_once:
            return (
                "目标机器的终端连接已中断。请检查节点连接后重新启动，不会自动重发请求。"
            )
        return _error_detail(self.kvm, self.stage)

    def _boot(self, secret_box):
        generation = self.generation
        try:
            super()._boot(secret_box)
        finally:
            # The base class can expose an error just before returning. A
            # concurrent retry may already own a newer container and marker.
            with self.lock:
                if self.generation == generation:
                    self.container.unpublish()

    def stop(self, poweroff=True, *, shutdown=False):
        with self.lock:
            if not shutdown and not self.closed:
                if self.active:
                    raise Invalid(409, "请先结束正在运行的请求和终端连接。")
                write_private(self.container.active, "-")
            super().stop(poweroff, shutdown=shutdown)

    def _disconnect(self, p, graceful):
        # Docker run --interactive: EOF requests a guest shutdown. Leave time
        # for ACPI and qcow2 flushing; never terminate a foreign container.
        with contextlib.suppress(OSError, ValueError):
            p.stdin.close()
        try:
            if self.kvm or graceful:
                try:
                    p.wait(timeout=58 if self.kvm else 10)
                    return
                except subprocess.TimeoutExpired:
                    pass
            fleet.terminate_group(p)
        finally:
            p.stdout.close()

    def _stop(self, thread, poweroff, owned_only):
        with self.idle:
            self.idle.wait_for(lambda: not self.active, timeout=15)
            self.detail = "正在关闭虚拟机" if self.kvm else "正在关闭容器"
            can_snapshot = self.process is not None and self.since is not None
        if can_snapshot:
            with contextlib.suppress(
                OSError,
                ValueError,
                KeyError,
                TypeError,
                http.client.HTTPException,
                RecursionError,
                subprocess.SubprocessError,
            ):
                self._snapshot()
        self.stopping.set()
        if thread:
            thread.join()
        done = False
        try:
            self.container.reap()
            done = True
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        with self.lock:
            self.owns_vm = not done
            self.state = "stopped" if done else "error"
            self.detail = (
                "已停止，独立数据卷已保留"
                if done
                else "目标机器未确认停机，请先检查连接。"
            )
            self.since = None
            self.enabled = False

    def recover(self):
        marker = self.container.active
        if not os.path.lexists(marker):
            return
        if (
            self.spec["mode"] != "deepseek"
            and private_text(marker) == self.container.tag
        ):
            self.start()
        elif self.spec["mode"] == "deepseek":
            self.detail = "需要再次输入上游 Key 才能启动"


class ClusterFleet(linux_worker.DockerFleet):
    def __init__(self, root):
        self.config = configuration(root)
        self.installers = {}
        super().__init__(root)

    def _machine(self, spec):
        node = spec["placement"]["node_id"]
        mutex = self.installers.setdefault(node, threading.Lock())
        return ClusterMachine(spec, mutex, self.directory, self.config)

    def _placement(self, spec):
        # The Guest constructor validates the complete saved placement, UUID
        # and engine identity. No SSH connection or Docker request is made.
        guest = ce.Guest(self.directory.parent, self.config, spec)
        return guest.runtime, guest.node

    def _available(self, identity, mode):
        return ce.slot_id(identity) and super()._available(identity, mode)

    def reserve_slot(self, data):
        valid = {
            "name",
            "mode",
            "upstream_key",
            "node_id",
            "runtime_type",
            "machine",
            "first",
            "proxy_id",
            "proxy_url",
            "proxy_expect",
        }
        if set(data) - valid or (
            "machine" in data and not isinstance(data["machine"], dict)
        ):
            raise Invalid(400, "不支持的节点配置。")
        first = data.get("first", ce.FIRST)
        if type(first) is not int or not ce.FIRST <= first <= 9999:
            raise Invalid(400, "无效的集群槽位编号。")
        dest = ce.parse_location(
            data.get("node_id"), data.get("runtime_type"), data.get("machine")
        )
        if dest["node_id"] == "local" and not Path("/dev/kvm").is_char_device():
            raise Invalid(409, "本机没有 /dev/kvm，请选择已开启 KVM 的宿主机。")
        try:
            dest["engine"] = ce.Engine(self.config, dest["node_id"]).identifier()
        except (OSError, ValueError, subprocess.SubprocessError):
            raise Invalid(
                503, "连接不到所选的 Docker 节点，请检查集群连接和机器架构。"
            ) from None
        dest["uuid"] = str(uuid.uuid4())
        return self.add(
            data.get("name"),
            data.get("mode"),
            data.get("upstream_key"),
            reserve=True,
            first=first,
            placement=dest,
            proxy_id=data.get("proxy_id"),
            proxy_url=data.get("proxy_url"),
            proxy_expect=data.get("proxy_expect"),
        )

    def placements(self):
        """One local snapshot across creation, retirement and recovery.

        No remote calls. Do not use two successive inventory reads here:
        a slot being restored could move between them.
        """
        with self.lock:
            if self.closed:
                raise Invalid(503, "集群控制器正在关闭。")
            if self.machines or os.path.lexists(self.file):
                self._registry_matches()
            now = time.monotonic()
            live = list(self.machines.values())
            live.extend(m for m, until in self.pending.values() if until > now)
            nodes = {self._checked_spec(m.spec, m.spec["id"])[1] for m in live}
            archived = {entry["node_id"] for entry in self.trash()}
            return {"active": sorted(nodes), "retired": sorted(archived)}

    def retire(self, machine, *, binding=None, deadline=None):
        try:
            if binding is None:
                machine.container.check_host()
            return super().retire(machine, binding=binding, deadline=deadline)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise Invalid(
                503, "无法确认所选节点的停机状态，已保留槽位和磁盘。"
            ) from None


def main():
    if sys.platform != "linux" or os.getuid() != 0 or CLI_PLATFORM != "linux-x64":
        raise SystemExit("Orbit cluster worker requires an x86_64 Linux host")
    os.umask(0o077)
    root = Path(os.environ["SLOT_VM_HOME"])
    if not linux_docker.parameter(root) or root == Path("/") or root != vm.STATE:
        raise SystemExit("Invalid cluster home")
    port = int(os.environ["VM2API_TERMINAL_PORT"])
    if not 1024 <= port <= 65535:
        raise SystemExit("Invalid control port")
    token = linux_worker.worker_token()
    fleet.private_directory(root)
    fd = os.open(
        root / "worker.lock",
        os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        registry = ClusterFleet(root)
        with worker.Server(registry, port) as server:
            server.token = token
            stop = threading.Event()
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: stop.set())
            registry.recover()
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            try:
                while serving.is_alive() and not stop.wait(1):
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
