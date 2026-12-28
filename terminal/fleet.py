"""Local slot registry, private host metadata and VM lifecycle."""

import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import select
import selectors
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from datetime import date
from pathlib import Path

import offline
import vm
from guest_http import GuestPool
from slot.official import CLI_SHA, CLI_VERSION

MODES = ("demo", "native", "deepseek")
ID = re.compile(r"slot(?:[1-9][0-9]{0,3})?")
LOCAL_KEY = re.compile(r"slot-[A-Za-z0-9_-]{43}")
PROXY_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
PROXY_URL = re.compile(r"(?:socks5h|socks5|http)://[!-~]{4,2040}")
PROXY_EXPECT = re.compile(r"[0-9A-Fa-f:.]{0,45}")
MANAGEMENT_LIMIT = 4096
_MANAGEMENT_DEFAULT = {"revision": 0, "supplier": None, "subscription_expires_at": None}
_MANAGEMENT_MAX = 2**53 - 1


def local_egress_id(proxy_id):
    """`px-local` / `px-local-node-<node>`: the machine's own egress row.

    The original pool calls these local egress entries. They carry no proxy
    address; binding one keeps the slot on that machine's address, so the
    slot gets no proxy environment and the egress guard has nothing to probe.
    """
    return isinstance(proxy_id, str) and (
        proxy_id == "px-local" or proxy_id.startswith("px-local-node-")
    )


def proxy_url_valid(proxy_id, proxy_url):
    if not isinstance(proxy_url, str):
        return False
    if local_egress_id(proxy_id):
        return proxy_url == ""
    return PROXY_URL.fullmatch(proxy_url) is not None


def proxy_spec(proxy_id, proxy_url, proxy_expect=None):
    """Validate one optional egress binding for a slot specification."""
    if proxy_id is None and proxy_url is None:
        return None, None, None
    if not isinstance(proxy_id, str) or not PROXY_ID.fullmatch(proxy_id):
        raise Invalid(400, "无效的出口代理编号。")
    if not proxy_url_valid(proxy_id, proxy_url):
        raise Invalid(400, "无效的出口代理地址。")
    if proxy_expect is None:
        proxy_expect = ""
    if not isinstance(proxy_expect, str) or not PROXY_EXPECT.fullmatch(proxy_expect):
        # An unreadable hint only means "unknown"; it is never a reason to
        # refuse a binding whose real proof is the egress measurement.
        proxy_expect = ""
    return proxy_id, proxy_url, proxy_expect


def valid_binding(spec):
    """A persisted slot carries both halves of a binding, or neither."""
    if "proxy_id" not in spec and "proxy_url" not in spec:
        return True
    return (
        isinstance(spec.get("proxy_id"), str)
        and PROXY_ID.fullmatch(spec["proxy_id"]) is not None
        and proxy_url_valid(spec["proxy_id"], spec.get("proxy_url"))
        and isinstance(spec.get("proxy_expect", ""), str)
        and PROXY_EXPECT.fullmatch(spec.get("proxy_expect", "")) is not None
    )


def runtime_proxy(spec):
    """An explicitly selected local exit is persisted with an empty URL only."""
    if not valid_binding(spec):
        raise Invalid(500, "槽位出口绑定无效。")
    return None if local_egress_id(spec.get("proxy_id")) else spec.get("proxy_url")


class Invalid(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise Invalid(500, "控制台目录必须归当前用户所有，权限为 700。")


def private_text(path, *, max_bytes=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf8") as f:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_nlink != 1
            or st.st_mode & 0o077
            or (max_bytes is not None and st.st_size > max_bytes)
        ):
            raise Invalid(500, "控制台文件必须为私有文件。")
        return f.read(max_bytes or 4_000_000)


def write_private(path, data):
    partial = path.with_suffix("." + secrets.token_hex(8))
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(partial, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            partial.unlink()
        raise


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Invalid(400, "控制请求包含重复字段。")
    return result


def dispatch_record(raw):
    """Accept only the two public switch fields, never guest diagnostics."""
    try:
        if len(raw) > 256:
            raise ValueError
        record = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
        if (
            not isinstance(record, dict)
            or record.keys() != {"enabled", "revision"}
            or type(record["enabled"]) is not bool
            or type(record["revision"]) is not int
            or not 0 < record["revision"] < 2**53
        ):
            raise ValueError
        return record
    except (ValueError, RecursionError, Invalid):
        raise Invalid(502, "接单状态响应格式无效。") from None


def _management_record(value):
    if (
        not isinstance(value, dict)
        or value.keys() != _MANAGEMENT_DEFAULT.keys()
        or type(value["revision"]) is not int
        or not 0 <= value["revision"] <= _MANAGEMENT_MAX
    ):
        raise Invalid(400, "请提交完整的管理备注和有效的版本。")
    supplier = value["supplier"]
    if supplier is not None and not (
        isinstance(supplier, str)
        and 1 <= len(supplier) <= 64
        and supplier.strip() == supplier
        and supplier.isprintable()
    ):
        raise Invalid(400, "供应商必须是 1 至 64 个可打印字符，且首尾不能有空白。")
    expires = value["subscription_expires_at"]
    if expires is not None:
        try:
            if not isinstance(expires, str) or not re.fullmatch(
                r"20[0-9]{2}-[0-9]{2}-[0-9]{2}", expires
            ):
                raise ValueError
            date.fromisoformat(expires)
        except ValueError:
            raise Invalid(400, "请填写 2000 至 2099 年的有效订阅到期日。") from None
    return value.copy()


@contextlib.contextmanager
def _management_lock(directory, *, write=False):
    # Lock the stable directory, not a file replaced on each revision. The
    # list takes one shared lock for all slots, including during worker swaps.
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise OSError
            flags = (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB
            deadline = time.monotonic() + 0.45
            while True:
                try:
                    fcntl.flock(fd, flags)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.005)
            yield fd
        finally:
            os.close(fd)
    except OSError:
        raise Invalid(503, "暂时无法安全读写槽位管理备注。") from None


def _read_management(path):
    try:
        raw = private_text(path, max_bytes=MANAGEMENT_LIMIT)
        value = _management_record(json.loads(raw, object_pairs_hook=unique_fields))
        if not value["revision"]:  # Version zero only denotes a missing sidecar.
            raise ValueError
        return value
    except FileNotFoundError:
        return _MANAGEMENT_DEFAULT.copy()
    except (OSError, Invalid, ValueError, RecursionError):
        raise Invalid(503, "槽位管理备注不可读，请检查文件及权限。") from None


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def slot_env(instance):
    env = {
        k: os.environ[k]
        for k in ("HOME", "PATH", "USER", "LANG", "LOGNAME", "TMPDIR")
        if k in os.environ
    }
    env.update(SLOT_VM_HOME=str(vm.STATE), SLOT_INSTANCE=instance)
    return env


def key_for(mode, value):
    if mode == "deepseek":
        if (
            not isinstance(value, str)
            or not re.fullmatch(r"[!-~]{12,512}", value)
            or LOCAL_KEY.fullmatch(value)
        ):
            raise Invalid(400, "请输入 DeepSeek 上游 Key，启动后仅保留在运行内存中。")
        return value
    if value:
        raise Invalid(400, "此模式不接收上游 Key。")
    return None


def exited(process):
    # Keep our child's PID reserved until the whole group has been signalled.
    # poll()/wait() would free it even if a grandchild still held the pipe.
    pid = getattr(process, "pid", None)
    if not isinstance(pid, int):
        return process.poll() is not None
    if process.returncode is not None:
        return True
    try:
        if hasattr(os, "waitid"):
            flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
            return os.waitid(os.P_PID, pid, flags) is not None
        # macOS Python 3.11 lacks waitid. NOTE_EXIT also detects a zombie
        # when its descendants have inherited the still-open stdout pipe.
        with contextlib.closing(select.kqueue()) as queue:
            event = select.kevent(
                pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                fflags=select.KQ_NOTE_EXIT,
            )
            return bool(queue.control([event], 1, 0))
    except (ChildProcessError, ProcessLookupError):
        return True


def read_chunks(process, stopping, timeout=None):
    deadline = time.monotonic() + timeout if timeout is not None else None
    with selectors.DefaultSelector() as wait:
        wait.register(process.stdout, selectors.EVENT_READ)
        while not stopping.is_set() and not exited(process):
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError
            if not wait.select(0.1):
                continue
            part = os.read(process.stdout.fileno(), 8192)
            if not part:
                return
            yield part


def read_control(process, stopping, timeout=900):
    buf = bytearray()
    for part in read_chunks(process, stopping, timeout):
        buf.extend(part)
        if len(buf) > 1_048_576:
            raise ValueError
        while (pos := buf.find(b"\n")) >= 0:
            line = bytes(buf[:pos]).strip()
            del buf[: pos + 1]
            yield line


def terminate_group(process):
    """Only called by the owner of a fresh start_new_session=True child."""
    if process.returncode is not None:
        return
    try:
        # A dead leader may still have live children. Keep it unreaped through
        # escalation, and never signal a PID that is no longer our child.
        if hasattr(os, "waitid"):
            os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        os.killpg(process.pid, signal.SIGTERM)
        time.sleep(0.3)
        os.killpg(process.pid, signal.SIGKILL)
    except (ChildProcessError, ProcessLookupError):
        pass
    except PermissionError:
        # Darwin reports EPERM for a group containing only a zombie.
        if not exited(process):
            raise
    process.wait(timeout=4)


class Machine:
    """One slot has one distinct VM, one private SSH forward and one provider."""

    def __init__(self, spec, installer, directory=None):
        self.spec = spec
        self.snapshot = None
        self.management_file = None
        if directory is not None:
            tag = hashlib.sha256(spec["key"].encode()).hexdigest()[:24]
            self.snapshot = directory / f"usage-{tag}.json"
            self.management_file = directory / f"management-{spec['id']}-{tag}.json"
        self.installer = installer
        self.lock = threading.RLock()
        self.idle = threading.Condition(self.lock)
        self.closed = False
        self.owns_vm = False
        self.active = 0
        self.state = "stopped"
        self.detail = "未连接"
        self.port = None
        self.process = None
        self._guest_pool = None
        self.cli = None
        self.cli_sha256 = None
        self.since = None
        self._dispatch = None
        self._dispatch_epoch = 0
        self.thread = None
        self.stopping = threading.Event()

    def public(self):
        with self.lock:
            return {
                "id": self.spec["id"],
                "name": self.spec["name"],
                "mode": self.spec["mode"],
                "model": "deepseek-flash"
                if self.spec["mode"] == "deepseek"
                else "sonnet",
                "state": self.state,
                "detail": self.detail,
                "active": self.active,
                "cli": self.cli,
                "cli_sha256": self.cli_sha256 if self.state == "ready" else None,
                "since": self.since,
                "proxy_id": self.spec.get("proxy_id"),
            }

    def begin_dispatch(self, write):
        with self.lock:
            if write:
                # Invalidate before sending a change, even if its reply is
                # lost. A concurrent older GET cannot republish stale state.
                self._dispatch_epoch += 1
                self._dispatch = None
            return self.since, self._dispatch_epoch

    def finish_dispatch(self, generation, record):
        with self.lock:
            if self.state != "ready" or generation != (self.since, self._dispatch_epoch):
                return
            if self._dispatch is None or record["revision"] > self._dispatch[1]["revision"]:
                self._dispatch = self.since, record.copy()

    def admin_row(self):
        # This cache is never an admission decision. The guest owns the
        # durable switch and checks it for each new turn.
        with self.lock:
            row = self.public()
            if (
                self.spec["mode"] == "native"
                and self.state == "ready"
                and self.since is not None
                and self._dispatch is not None
                and self._dispatch[0] == self.since
            ):
                row["dispatch"] = self._dispatch[1].copy()
            return row

    def _close_guest_pool(self):
        if self._guest_pool is not None:
            self._guest_pool.close()
            self._guest_pool = None

    def _new_pool(self):
        return GuestPool(self.port, self.process, self.since, exited)

    @contextlib.contextmanager
    def connection(self, *, http=False):
        with self.lock:
            if self.state != "ready" or not self.process or exited(self.process):
                self._close_guest_pool()
                raise Invalid(503, "该槽位尚未就绪。")
            if self._guest_pool is not None and not self._guest_pool.matches(
                self.port, self.process, self.since
            ):
                self._close_guest_pool()
            if http and self._guest_pool is None:
                self._guest_pool = self._new_pool()
            endpoint = self._guest_pool if http else self.port
            self.active += 1
        try:
            yield endpoint
        finally:
            with self.idle:
                self.active -= 1
                if not self.active:
                    self.idle.notify_all()

    def start(self, upstream=None):
        with self.lock:
            if self.closed:
                raise Invalid(503, "控制台正在关闭。")
            if self.state not in ("stopped", "error"):
                raise Invalid(409, "槽位已经启动或正在切换状态。")
            key_for(self.spec["mode"], upstream)
            self._close_guest_pool()
            self.cli = None
            self.cli_sha256 = None
            self.state = "booting"
            self.detail = "准备虚拟机"
            self.stopping.clear()
            # Pass the secret only as an in-process argument and over the SSH
            # stdin pipe, never through a shell, environment of the launcher or log.
            self.thread = threading.Thread(
                target=self._boot, args=([upstream],), daemon=True
            )
            self.thread.start()

    def _launch(self):
        self.port = free_port()
        self.detail = "启动 Debian"
        return subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(vm.BASE / "vm.py"),
                self.spec["mode"],
                "--managed",
                "--port",
                str(self.port),
            ],
            cwd=vm.BASE,
            env=slot_env(self.spec["id"]),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            start_new_session=True,
        )

    def _connected(self):
        """Check this generation and optionally return its verified HTTP pool."""

    def _boot_line(self, line):
        """A transport may enforce additional checks before the config handshake."""

    def _boot_error(self):
        return "未能连接。请检查磁盘、网络及同一虚拟机的其他 API 窗口。"

    def _boot(self, secret_box):
        p = None
        ready = False
        verified = None
        integrity_failed = False
        acquired = False
        try:
            # Another VM may be provisioning for minutes. A cancelled slot
            # must release its own launch thread without waiting for that VM.
            while not self.installer.acquire(timeout=0.1):
                if self.stopping.is_set():
                    return
            acquired = True
            if self.stopping.is_set():
                return
            p = self._launch()
            with self.lock:
                self.process = p
                if self.stopping.is_set():
                    return
            configured = False
            dispatch = None
            announced = False
            for line in read_control(p, self.stopping):
                if self.stopping.is_set():
                    return
                self._boot_line(line)
                if line == b"@slot:poweron" and not configured:
                    # vm.py waits for this acknowledgement before asking
                    # Lima to start a new or stopped guest.
                    self.owns_vm = True
                    if p.stdin.write(b"start\n") != 6:
                        raise OSError
                elif line == b"@slot:integrity-failed":
                    integrity_failed = True
                    raise OSError
                elif line.startswith(b"@slot:verified "):
                    if (
                        verified
                        or self.cli != CLI_VERSION
                        or line != b"@slot:verified " + CLI_SHA.encode("ascii")
                    ):
                        integrity_failed = True
                        raise OSError
                    verified = line.split()[1].decode("ascii")
                elif line == b"@slot:config" and not configured:
                    # Never send any configuration to an unverified installation.
                    if not verified or self.cli != CLI_VERSION:
                        integrity_failed = True
                        raise OSError
                    self.detail = "预热 Claude Code"
                    payload = (
                        json.dumps(
                            {
                                "client_key": self.spec["key"],
                                "upstream_key": secret_box.pop(),
                                "proxy_url": runtime_proxy(self.spec),
                            }
                        ).encode()
                        + b"\n"
                    )
                    if p.stdin.write(payload) != len(payload):
                        raise OSError
                    del payload
                    configured = True
                elif line.startswith(b"@slot:dispatch ") and configured and self.spec["mode"] == "native":
                    if announced:
                        raise Invalid(502, "重复的接单状态。")
                    announced = True
                    dispatch = dispatch_record(line.removeprefix(b"@slot:dispatch "))
                elif line == b"@slot:ready" and configured:
                    warm_pool = self._connected()
                    with self.lock:
                        # Publish the checked channel together with its generation.
                        # A concurrent stop cannot make a stale pool available.
                        self._guest_pool = warm_pool
                        if self.stopping.is_set():
                            return
                        self.state = "ready"
                        self.cli_sha256 = verified
                        self.detail = "已就绪"
                        self.since = int(time.time() * 1000)
                        self._dispatch_epoch += 1
                        self._dispatch = None if dispatch is None else (self.since, dispatch)
                        if warm_pool is not None:
                            warm_pool.since = self.since
                        ready = True
                    break
                elif not verified and re.fullmatch(rb"[0-9.]+ \(Claude Code\)", line):
                    self.cli = line.decode().split()[0]
                elif b"Converting" in line:
                    self.detail = "建立独立磁盘"
                elif b"SSH connection" in line:
                    self.detail = "连接虚拟机"
                elif b"READY." in line:
                    self.detail = "同步程序"
            else:
                raise OSError
            self.installer.release()
            acquired = False
            for _ in read_chunks(p, self.stopping):
                pass
        except (OSError, Invalid, ValueError, subprocess.SubprocessError):
            pass
        finally:
            secret_box.clear()
            try:
                if p is not None:
                    self._disconnect(p, ready)
            finally:
                # Do not hand off a shared .part file to the next installer
                # until the previous group has stopped writing to it.
                if acquired:
                    self.installer.release()
            with self.lock:
                self._close_guest_pool()
                self.process = None
                self.since = None
                if self.state != "stopping":
                    self.state = "error"
                    self.detail = (
                        "Claude Code 原版校验失败，已阻止启动。请核对版本和安装文件。"
                        if integrity_failed
                        else self._boot_error()
                    )

    @staticmethod
    def _disconnect(p, graceful):
        with contextlib.suppress(OSError, ValueError):
            p.stdin.close()
        try:
            if graceful:
                deadline = time.monotonic() + 6
                while not exited(p) and time.monotonic() < deadline:
                    time.sleep(0.05)
            terminate_group(p)
        finally:
            p.stdout.close()

    def offline_usage(self):
        if not self.snapshot or not self.snapshot.exists():
            return None
        try:
            return offline.restore(json.loads(private_text(self.snapshot)))
        except (Invalid, ValueError, OSError, TypeError, KeyError, RecursionError):
            return None

    def stop(self, poweroff=True, *, shutdown=False):
        with self.lock:
            if shutdown:
                self.closed = True
                if self.state in ("stopped", "error") and not self.owns_vm:
                    self._close_guest_pool()
                    return
            if self.state == "stopping":
                return
            if self.active and poweroff and not shutdown:
                raise Invalid(409, "仍有请求正在处理，请结束后再关闭。")
            self._close_guest_pool()
            # During a console shutdown, never stop a VM already running
            # before we connected. A confirmed manual stop can still do so.
            owned_only = shutdown or self.state == "booting"
            if self.state == "booting":
                self.stopping.set()
            self.state = "stopping"
            self.detail = "等待请求结束" if self.active else "正在关闭"
            current = self.thread
            self.thread = threading.Thread(
                target=self._stop, args=(current, poweroff, owned_only), daemon=True
            )
            self.thread.start()

    def _stop(self, thread, poweroff, owned_only):
        with self.idle:
            self.idle.wait_for(lambda: not self.active)
            self.detail = "正在关闭"
            p = self.process
        if p and self.snapshot and self.since and self.port:
            # The guest ledger remains authoritative if the tunnel was lost.
            with contextlib.suppress(
                OSError,
                ValueError,
                TypeError,
                KeyError,
                http.client.HTTPException,
                RecursionError,
            ):
                if not exited(p):
                    report = offline.capture(self.port, self.spec["key"])
                    write_private(self.snapshot, json.dumps(report))
        # Only the launcher thread owns its pipes, process group and wait().
        self.stopping.set()
        if thread:
            # This is already a background worker. Never mark the slot
            # restartable while a prior generation still owns its state.
            thread.join()
        if owned_only and not self.owns_vm:
            poweroff = False
        ok = True
        if poweroff and (vm.STATE / "vm" / self.spec["id"] / "lima.yaml").exists():
            try:
                stop = subprocess.Popen(
                    [sys.executable, "-B", str(vm.BASE / "vm.py"), "stop"],
                    cwd=vm.BASE,
                    env=slot_env(self.spec["id"]),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                try:
                    ok = stop.wait(timeout=120) == 0
                except subprocess.TimeoutExpired:
                    terminate_group(stop)
                    ok = False
            except (subprocess.SubprocessError, OSError):
                ok = False
        with self.lock:
            if poweroff and ok:
                self.owns_vm = False
            self.state = "stopped" if ok else "error"
            self.detail = (
                ("虚拟机已关闭" if poweroff else "接口已断开")
                if ok
                else "关机失败，请查看 vm.py status"
            )
            self.since = None


class Fleet:
    def __init__(self, directory):
        self.directory = Path(directory)
        private_directory(self.directory)
        self.file = self.directory / "slots.json"
        self.machines = {}
        self.pending = {}
        self.committed = {}
        self.lock = threading.RLock()
        self.closed = False
        self.installer = threading.Lock()
        if self.file.exists():
            specs = json.loads(private_text(self.file))
            for spec in specs:
                if (
                    not ID.fullmatch(spec["id"])
                    or spec["id"] in self.machines
                    or spec["mode"] not in MODES
                    or not LOCAL_KEY.fullmatch(spec["key"])
                    or any(m.spec["key"] == spec["key"] for m in self.machines.values())
                    or not valid_binding(spec)
                ):
                    raise Invalid(500, "槽位配置有误。")
                self.machines[spec["id"]] = self._machine(spec)

    def _machine(self, spec):
        return Machine(spec, self.installer, self.directory)

    def _available(self, identity, mode):
        return not os.path.lexists(self.directory.parent / "vm" / identity)

    def add(
        self,
        name,
        mode,
        upstream=None,
        *,
        start=True,
        reserve=False,
        first=1,
        placement=None,
        proxy_id=None,
        proxy_url=None,
        proxy_expect=None,
    ):
        if (
            not isinstance(name, str)
            or not 1 <= len(name.strip()) <= 36
            or not name.isprintable()
            or mode not in MODES
        ):
            raise Invalid(400, "请填写 1 至 36 个字符的槽位名并选择模式。")
        if type(first) is not int or not 1 <= first <= 9999:
            raise Invalid(400, "无效的起始编号。")
        key_for(mode, upstream)
        proxy_id, proxy_url, proxy_expect = proxy_spec(proxy_id, proxy_url, proxy_expect)
        with self.lock:
            if self.closed:
                raise Invalid(503, "控制台正在关闭。")
            now = time.monotonic()
            self.pending = {k: v for k, v in self.pending.items() if v[1] > now}
            self.committed = {k: v for k, v in self.committed.items() if v[1] > now}
            if len(self.machines) + len(self.pending) >= 9999:
                raise Invalid(409, "槽位数量达到上限。")
            name = name.strip()
            if any(m.spec["name"] == name for m in self.machines.values()) or any(
                m.spec["name"] == name for m, _ in self.pending.values()
            ):
                raise Invalid(409, "这个名称已使用。")
            # A fresh registration must never adopt an old guest's private
            # disk or CLI profile, even if the registry was moved or restored.
            for idx in range(first, 10000):
                identity = "slot" if idx == 1 else f"slot{idx}"
                if (
                    identity not in self.machines
                    and identity not in self.pending
                    and self._available(identity, mode)
                ):
                    break
            else:
                raise Invalid(409, "没有空闲的虚拟机编号。")
            spec = {
                "id": identity,
                "name": name,
                "mode": mode,
                "key": "slot-" + secrets.token_urlsafe(32),
            }
            if placement is not None:
                spec["placement"] = placement
            if proxy_id is not None:
                spec["proxy_id"] = proxy_id
                spec["proxy_url"] = proxy_url
                spec["proxy_expect"] = proxy_expect
            m = self._machine(spec)
            if reserve:
                m.reservation_id = secrets.token_urlsafe(32)
                self.pending[identity] = (m, now + 120)
                return m
            self._save(m)
            if start:
                m.start(upstream)
        return m

    def _save(self, machine, *, updated=None):
        # Creating and rebinding share this writer. Preserve insertion order,
        # and never publish a new binding in memory before it is durable.
        identity = machine.spec["id"]
        specs = {i: m.spec for i, m in self.machines.items()}
        specs[identity] = machine.spec if updated is None else updated
        write_private(
            self.file,
            json.dumps(list(specs.values()), ensure_ascii=False),
        )
        machine.spec = specs[identity]
        self.machines[identity] = machine

    def finish(self, identity, commit, reservation_id, upstream=None, *, retry=False):
        with self.lock:
            if self.closed:
                raise Invalid(503, "控制台正在关闭。")
            entry = self.pending.get(identity)
            if retry and commit and not entry:
                # A dropped HTTP acknowledgement must never launch a second VM.
                done = self.committed.get(identity)
                if (
                    done
                    and done[1] > time.monotonic()
                    and isinstance(reservation_id, str)
                    and reservation_id.isascii()
                    and secrets.compare_digest(
                        done[0], hashlib.sha256(reservation_id.encode()).digest()
                    )
                ):
                    return self.machines[identity]
            if (
                not entry
                or entry[1] <= time.monotonic()
                or not isinstance(reservation_id, str)
                or not reservation_id.isascii()
                or not secrets.compare_digest(entry[0].reservation_id, reservation_id)
            ):
                raise Invalid(409, "创建申请已失效。")
            machine, _ = entry
            if not commit:
                self.pending.pop(identity)
                return None
            key_for(machine.spec["mode"], upstream)
            self._save(machine)
            self.pending.pop(identity)
            self.committed[identity] = (
                hashlib.sha256(reservation_id.encode()).digest(),
                time.monotonic() + 120,
            )
            machine.reservation_id = None
            machine.start(upstream)
            return machine

    def select(self, identity):
        with self.lock:
            if identity not in self.machines:
                raise Invalid(404, "找不到这个槽位。")
            return self.machines[identity]

    def set_proxy(self, identity, proxy_id=None, proxy_url=None, proxy_expect=None):
        """Change or clear the egress binding of one idle slot."""
        proxy_id, proxy_url, proxy_expect = proxy_spec(proxy_id, proxy_url, proxy_expect)
        with self.lock:
            if self.closed:
                raise Invalid(503, "控制台正在关闭。")
            machine = self.machines.get(identity)
            if machine is None:
                raise Invalid(404, "找不到这个槽位。")
            with machine.lock:
                if (
                    machine.state != "stopped"
                    or machine.active
                    or machine.process is not None
                    or getattr(machine, "owns_vm", False)
                ):
                    raise Invalid(409, "请先停止槽位再更换出口代理。")
                updated = machine.spec.copy()
                if proxy_id is None:
                    updated.pop("proxy_id", None)
                    updated.pop("proxy_url", None)
                    updated.pop("proxy_expect", None)
                else:
                    updated["proxy_id"] = proxy_id
                    updated["proxy_url"] = proxy_url
                    updated["proxy_expect"] = proxy_expect
                self._save(machine, updated=updated)
            return machine

    def auth(self, key):
        if isinstance(key, str) and LOCAL_KEY.fullmatch(key):
            with self.lock:
                for m in self.machines.values():
                    if secrets.compare_digest(key, m.spec["key"]):
                        return m
        raise Invalid(401, "本地 API Key 无效。")

    def public(self):
        with self.lock:
            return [m.public() for m in self.machines.values()]

    def admin_slots(self):
        # Never attach administrative notes to spec, Machine.public or guest API.
        with self.lock:
            machines = list(self.machines.values())
        rows = [m.admin_row() for m in machines]
        native = [(r, m) for r, m in zip(rows, machines) if r["mode"] == "native"]
        if native:
            for row, _ in native:
                row["management"] = None  # Unreadable is distinct from never set.
            with contextlib.suppress(Invalid), _management_lock(self.directory):
                for row, machine in native:
                    with contextlib.suppress(Invalid):
                        row["management"] = _read_management(machine.management_file)
        return rows

    def set_management(self, machine, value):
        if machine.spec["mode"] != "native":
            raise Invalid(400, "仅原生槽位支持管理备注。")
        record = _management_record(value)
        with _management_lock(self.directory, write=True) as fd, self.lock:
            if self.closed or self.machines.get(machine.spec["id"]) is not machine:
                raise Invalid(409, "槽位已变更，请刷新后重试。")
            path = machine.management_file
            if record["revision"] != _read_management(path)["revision"]:
                raise Invalid(409, "槽位管理备注已更新，请刷新后重试。")
            if record["revision"] == _MANAGEMENT_MAX:
                raise Invalid(409, "槽位管理备注版本已达上限。")
            record["revision"] += 1
            write_private(path, json.dumps(record, ensure_ascii=False))
            os.fsync(fd)
        return record

    def close(self):
        with self.lock:
            self.closed = True
            machines = list(self.machines.values())
            for m in machines:
                m.stop(shutdown=True)
        for m in machines:
            if m.thread:
                m.thread.join()
