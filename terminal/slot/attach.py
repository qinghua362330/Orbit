"""Open the guest's official CLI without ever handing it a provider key from the web."""

import contextlib
import hashlib
import json
import os
import re
import signal
import socket
import stat
import struct
import subprocess
import tempfile
import threading
from pathlib import Path

import privacy
from official import CLI_PATH, IntegrityError, OfficialCLI
from proxyenv import apply as apply_proxy

ADDRESS = b"\0slot-local-console-v1"


def _owner(sock):
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    return struct.unpack("3i", creds)[1] == os.getuid()


@contextlib.contextmanager
def share_local_access(key, port, *, native=False):
    # Linux abstract sockets leave no file. Never send an upstream credential.
    if not re.fullmatch(r"slot-[A-Za-z0-9_-]{43}", key) or port != 8787:
        raise ValueError("Invalid local credential or port")
    payload = json.dumps([None if native else key, port]).encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(ADDRESS)
        listener.listen(2)
        listener.settimeout(0.25)
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                    with conn:
                        conn.settimeout(2)
                        if _owner(conn):
                            conn.sendall(payload)
                except TimeoutError:
                    continue
                except OSError:
                    if stop.is_set():
                        break

        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=3)


def current():
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.connect(ADDRESS)
        if not _owner(sock):
            raise ValueError
        with sock.makefile("rb") as f:
            key, port = json.loads(f.read(256))
        if (
            key is not None and not re.fullmatch(r"slot-[A-Za-z0-9_-]{43}", key)
        ) or port != 8787:
            raise ValueError
        return key, port


def private_home(key):
    tag = hashlib.sha256(key.encode()).hexdigest()[:24]
    folder = Path.home() / ".local" / "state" / "slot-screen" / tag
    folder.mkdir(mode=0o700, exist_ok=True, parents=True)
    st = folder.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("Invalid screen directory")
    return folder


def main():
    os.umask(0o077)
    try:
        key, port = current()
    except (TypeError, ValueError, OSError):
        raise SystemExit("本机控制台未连接此虚拟机。")
    if not os.isatty(0):
        raise SystemExit("原版客户端需要控制终端。")
    cli = OfficialCLI()
    env = {
        "HOME": str(Path.home()),
        "PATH": os.environ["PATH"],
        "TERM": "xterm-256color",
        "COLORTERM": "truecolor",
        "LANG": "C.UTF-8",
        "DISABLE_AUTOUPDATER": "1",
    }
    home = Path.home() if key is None else private_home(key)
    # `docker exec` does not inherit the guest gateway's environment, so the
    # binding is read from the private file the gateway wrote at startup.
    try:
        env = apply_proxy(env)
    except ValueError:
        raise SystemExit("出口代理配置无效，已拒绝启动终端。") from None
    workspace = home / "workspace"
    workspace.mkdir(mode=0o700, exist_ok=True)
    if workspace.is_symlink() or not workspace.is_dir():
        raise SystemExit("无效的终端工作目录。")
    if key is None:
        # The local administrator runs an ordinary interactive Claude Code.
        # Its approvals, settings, tools and profile belong to the guest.
        os.chdir(workspace)
        cli.execute([], privacy.apply(env, home))
        return 1
    # Key-scoped directories retain interactive preferences, separate from
    # the native profile. The client talks only to the metered guest gateway.
    args = [
        str(CLI_PATH),
        "--restricted",
        "--tools",
        "",
        "--strict-mcp-config",
        "--settings",
        '{"disableAllHooks":true,"autoMemoryEnabled":false}',
        "--model",
        "sonnet",
    ]
    with (
        contextlib.closing(cli),
        tempfile.TemporaryDirectory(prefix="slot-console-") as tmp,
        cli.open() as exe,
    ):
        env.update(
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            ENABLE_TOOL_SEARCH="false",
            CLAUDE_CODE_MAX_RETRIES="0",
            HOME=str(home),
            TMPDIR=tmp,
            CLAUDE_CONFIG_DIR=str(home / "config"),
            ANTHROPIC_BASE_URL=f"http://127.0.0.1:{port}",
            ANTHROPIC_AUTH_TOKEN=key,
        )
        with subprocess.Popen(
            args,
            env=env,
            cwd=workspace,
            executable=f"/proc/self/fd/{exe.fileno()}",
            pass_fds=(exe.fileno(),),
        ) as proc:

            def hangup(*_):
                proc.terminate()

            signal.signal(signal.SIGHUP, hangup)
            signal.signal(signal.SIGTERM, hangup)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            return proc.wait()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except IntegrityError as exc:
        raise SystemExit(str(exc)) from None
