"""Docker transport for Orbit terminal slots on the local Linux host.

The controller alone has Docker access. Only the guest HOME, socket directory
and read-only signed CLI are mounted. No browser input becomes a command,
image, network, host path, Docker label or environment variable, except the
validated egress proxy binding of this one slot.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import time
from pathlib import Path

from fleet import (
    ID,
    MODES,
    PROXY_URL,
    Invalid,
    private_directory,
    private_text,
    write_private,
)
from slot.official import CLI_PATH, CLI_SIZE
from slot.proxyenv import BYPASS, NAMES as PROXY_NAMES

DOCKER = "/usr/bin/docker"
GUEST = 32271
GUEST_GROUP = 32271
DEFAULT_IMAGE = "vm2api/terminal-slot:va5"
DEFAULT_NETWORK = "va-claude-private"
DEFAULT_CLI = "/opt/vm2api/terminal-claude/bin/claude"
CONTAINER = re.compile(r"[0-9a-f]{64}")
ENV = {
    "LANG": "C.UTF-8",
    "PATH": "/usr/bin:/bin",
    "DOCKER_CONFIG": "/var/empty",
    "TERM": "xterm-256color",
}


class DockerError(OSError):
    """Never propagate raw Docker diagnostics, paths, stdin or user data."""


def check(ok):
    if not ok:
        raise DockerError("Terminal container invariant failed")


def guest_directory(path, *, strict=False, existing=False):
    if not existing and not os.path.lexists(path):
        path.mkdir(mode=0o700)
        os.chown(path, GUEST, GUEST_GROUP, follow_symlinks=False)
    st = path.lstat()
    check(
        stat.S_ISDIR(st.st_mode)
        and st.st_uid == GUEST
        and st.st_gid == GUEST_GROUP
        and (st.st_mode & 0o022) == 0
        and (not strict or stat.S_IMODE(st.st_mode) == 0o700)
    )


def execution(*args, timeout=12):
    result = subprocess.run(
        [DOCKER, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=ENV,
        timeout=timeout,
        check=False,
    )
    check(result.returncode == 0)
    return result.stdout.decode("utf-8").strip()


def parameter(path):
    return (
        path.is_absolute()
        and path.resolve() == path
        and re.fullmatch(r"/[A-Za-z0-9._/-]+", str(path))
    )


def proxy_env_args(proxy_url):
    """`docker run --env` pairs that force every guest process through the proxy.

    HTTP proxies are compatible with the CLI as-is. For a SOCKS binding
    the managed process will supply a private HTTP endpoint instead.
    """
    if proxy_url is None:
        return []
    check(PROXY_URL.fullmatch(proxy_url))
    # SOCKS credentials travel only in the verified control pipe. The slot
    # owns its CONNECT endpoint, which doesn't exist until after startup.
    if proxy_url.startswith(("socks5://", "socks5h://")):
        return []
    args = []
    for name in PROXY_NAMES:
        args += ["--env", f"{name}={proxy_url}"]
    args += ["--env", "NO_PROXY=" + BYPASS, "--env", "no_proxy=" + BYPASS]
    return args


class Container:
    """All mutations and attach operations target the checked full container ID."""

    def __init__(self, root, identity, tag):
        check(parameter(root) and ID.fullmatch(identity) and CONTAINER.fullmatch(tag))
        self.root = root
        self.identity = identity
        self.tag = tag
        namespace = hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
        self.name = f"vm2api-cc-{namespace}-{identity}"
        self.folder = root / "vm" / identity
        self.home = self.folder / "home"
        self.run = self.folder / "run"
        self.sock = self.run / "http.sock"
        self.live = root / "control" / f"{identity}.live"
        self.active = root / "control" / f"{identity}.active"
        self.restored_disk = None

    @classmethod
    def from_spec(cls, root, spec):
        # The public API key never enters this process. The local transport
        # secret is independent, random and scoped to one guest.
        tag = hashlib.sha256(spec["key"].encode("ascii")).hexdigest()
        return cls(root, spec["id"], tag)

    def current(self):
        cid = execution(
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
        check(CONTAINER.fullmatch(cid))
        identity = execution(
            "inspect",
            "--type",
            "container",
            "--format",
            '{{.Name}}|{{index .Config.Labels "vm2api.terminal.owner"}}|'
            '{{range .Mounts}}{{if eq .Destination "/home/slot"}}{{.Source}}{{end}}{{end}}',
            cid,
        )
        check(identity == f"/{self.name}|{self.tag}|{self.home}")
        return cid

    def reap(self):
        cid = self.current()
        if cid is None:
            return
        # The guest watches stdin, and --rm usually already handled this.
        # Only a failed or interrupted previous controller should get here.
        try:
            execution("stop", "--time", "20", cid, timeout=30)
        except DockerError:
            if self.current() is not None:
                raise
        for _ in range(20):
            if self.current() is None:
                return
            time.sleep(0.1)
        raise DockerError("Container did not stop")

    def disk_proof(self):
        """Read only the host-owned registration and directory identities."""
        check(parameter(self.folder))
        folder = self.folder.lstat()
        check(
            stat.S_ISDIR(folder.st_mode)
            and folder.st_uid == os.getuid()
            and not folder.st_mode & 0o077
            and private_text(self.folder / "owner", max_bytes=128) == self.tag
        )
        guest_directory(self.home, existing=True)
        home = self.home.lstat()
        # docker ps's volume filter can match only a destination, not the
        # source of a bind mount. Ask Docker for a boolean; never collect the
        # other containers' environment, mount paths or labels.
        ids = execution("ps", "--all", "--no-trunc", "--format", "{{.ID}}").splitlines()
        check(len(ids) <= 4096 and all(CONTAINER.fullmatch(cid) for cid in ids))
        match = (
            '{{range .Mounts}}{{if eq .Source "'
            + str(self.home)
            + '"}}busy{{end}}{{end}}'
        )
        for offset in range(0, len(ids), 128):
            check(
                not execution(
                    "inspect",
                    "--type",
                    "container",
                    "--format",
                    match,
                    *ids[offset : offset + 128],
                )
            )
        return hashlib.sha256(
            f"{self.tag}:{folder.st_dev}:{folder.st_ino}:{home.st_dev}:{home.st_ino}".encode()
        ).hexdigest()

    def provision(self):
        check(len(os.fsencode(self.sock)) < 108)
        stamp = self.folder / "owner"
        restoring = self.restored_disk is not None
        if restoring:
            check(self.disk_proof() == self.restored_disk)
        elif os.path.lexists(self.folder):
            private_directory(self.folder)
            check(private_text(stamp) == self.tag)
        else:
            private_directory(self.folder)
            write_private(stamp, self.tag)
        guest_directory(self.home, existing=restoring)
        guest_directory(self.run, strict=True)
        guest_directory(self.home / "workspace")
        # Refuse a substituted mountpoint. The host never follows a guest's
        # symlink, chowns an existing file or reads its account/profile.
        guest_directory(self.home / ".local")
        guest_directory(self.home / ".local/bin")
        mount = self.home / ".local/bin/claude"
        if not os.path.lexists(mount):
            fd = os.open(
                mount, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o500
            )
            try:
                os.fchown(fd, GUEST, GUEST_GROUP)
            finally:
                os.close(fd)
        st = mount.lstat()
        check(
            stat.S_ISREG(st.st_mode)
            and st.st_nlink == 1
            and st.st_uid == GUEST
            and st.st_size == 0
        )

    def run_command(self, mode, cli, image_id, network, proxy_url=None):
        check(mode in MODES and re.fullmatch(r"sha256:[0-9a-f]{64}", image_id))
        check(
            parameter(Path(cli))
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}", network)
            and network not in ("host", "bridge", "none", "default")
        )
        check(proxy_url is None or PROXY_URL.fullmatch(proxy_url))
        return [
            DOCKER,
            "run",
            "--interactive",
            "--rm",
            "--pull=never",
            "--init",
            "--read-only",
            "--name",
            self.name,
            "--hostname",
            "cc-" + self.identity,
            "--label",
            "vm2api.terminal.owner=" + self.tag,
            "--label",
            "vm2api.terminal.id=" + self.identity,
            "--network",
            "none" if mode == "demo" else network,
            "--user",
            f"{GUEST}:{GUEST_GROUP}",
            "--security-opt",
            "no-new-privileges:true",
            "--cap-drop",
            "ALL",
            "--pids-limit",
            "512",
            "--cpus",
            "2",
            "--memory",
            "2560m",
            "--memory-swap",
            "2560m",
            "--stop-timeout",
            "25",
            "--ulimit",
            "nofile=4096:4096",
            "--ulimit",
            "core=0:0",
            "--log-driver=none",
            "--mount",
            f"type=bind,src={self.home},dst=/home/slot",
            "--mount",
            f"type=bind,src={self.run},dst=/run/cc-slot",
            "--mount",
            f"type=bind,src={cli},dst={CLI_PATH},readonly",
            "--shm-size",
            "256m",
            "--tmpfs",
            "/tmp:rw,exec,nosuid,nodev,size=768m,mode=1777",
            *proxy_env_args(proxy_url),
            image_id,
            mode,
        ]

    def launch(self, mode, proxy_url=None):
        cli = Path(os.environ.get("SLOT_CLAUDE_BIN", DEFAULT_CLI))
        network = os.environ.get("SLOT_DOCKER_NETWORK", DEFAULT_NETWORK)
        image = os.environ.get("SLOT_DOCKER_IMAGE", DEFAULT_IMAGE)
        check(parameter(cli) and re.fullmatch(r"[a-z0-9][a-z0-9._:/@-]{0,240}", image))
        st = cli.lstat()
        check(
            stat.S_ISREG(st.st_mode)
            and st.st_uid == GUEST
            and st.st_size == CLI_SIZE
            and st.st_nlink == 1
            and st.st_mode & stat.S_IXUSR
            and not st.st_mode & (0o022 | stat.S_ISUID | stat.S_ISGID)
        )
        image_id, marker = execution(
            "image",
            "inspect",
            "--format",
            '{{.Id}}|{{index .Config.Labels "vm2api.terminal.guest"}}',
            image,
        ).split("|")
        check(marker == "1")
        command = self.run_command(mode, cli, image_id, network, proxy_url)
        if mode != "demo":
            bridge = execution(
                "network",
                "inspect",
                "--format",
                '{{.Driver}}|{{index .Options "com.docker.network.bridge.enable_icc"}}',
                network,
            )
            check(bridge == "bridge|false")
        if self.restored_disk is None:
            self.reap()
        else:
            # Recovery must not evict a container that claimed the name.
            check(self.current() is None)
        self.provision()
        return subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            bufsize=0,
            env=ENV,
        )

    def publish(self):
        cid = self.current()
        check(cid is not None)
        write_private(self.live, json.dumps([self.tag, cid]))

    def attach_command(self, cid, lease):
        check(
            CONTAINER.fullmatch(cid)
            and re.fullmatch("[0-9a-f]{32}", lease)
            and self.current() == cid
        )
        return [
            DOCKER,
            "exec",
            "--interactive",
            "--tty",
            "--env",
            "KIN_PTY_LEASE=" + lease,
            "--user",
            f"{GUEST}:{GUEST_GROUP}",
            "--workdir",
            "/home/slot/workspace",
            cid,
            "/usr/bin/python3",
            "-IB",
            "/opt/terminal/guest.py",
            "attach",
        ]


@contextlib.contextmanager
def terminal_lease(folder):
    # This private file is empty. The guest unlinks it as soon as both
    # sides have the inode open. Only the host PTY process owns a lock.
    name = secrets.token_hex(16)
    path = folder / ("pty-" + name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fchmod(fd, 0o444)
        yield name
    finally:
        os.close(fd)
        path.unlink(missing_ok=True)


def attach(root, identity):
    try:
        check(ID.fullmatch(identity) and parameter(root))
        tag, cid = json.loads(private_text(root / "control" / f"{identity}.live"))
        container = Container(root, identity, tag)
        with terminal_lease(container.run) as lease:
            command = container.attach_command(cid, lease)
            # Inherit the authenticated Rust PTY, but not the lease descriptor.
            # Disconnecting the WebSocket releases the lock even on SIGKILL.
            result = subprocess.run(command, env=ENV, close_fds=True, check=False)
            raise SystemExit(result.returncode)
    except (
        Invalid,
        OSError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
        RuntimeError,
    ):
        raise SystemExit("Orbit 终端连接失败，请核对槽位的运行状态。") from None
