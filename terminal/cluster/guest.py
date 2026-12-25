#!/usr/bin/python3 -IB
"""Only allow the fixed terminal, local HTTP bridge and managed gateway."""

import contextlib
import fcntl
import os
import re
import signal
import socket
import stat
import sys
import threading
from pathlib import Path

sys.path.insert(0, "/opt/orbit")


def relay():
    # 'docker exec -i' carries a byte stream, not a TTY. The listen address is
    # fixed to the loopback of this guest, including when it has a public exit.
    with socket.create_connection(("127.0.0.1", 8787), 10) as sock:
        sock.settimeout(None)

        def incoming():
            with contextlib.suppress(OSError):
                while chunk := os.read(0, 65536):
                    sock.sendall(chunk)
                sock.shutdown(socket.SHUT_WR)

        threading.Thread(target=incoming, daemon=True).start()
        while chunk := sock.recv(65536):
            view = memoryview(chunk)
            while view:
                view = view[os.write(1, view) :]


def console(action):
    lease = os.environ.pop("ORBIT_PTY_LEASE", "")
    if not re.fullmatch("[0-9a-f]{32}", lease):
        return 2
    state = Path("/tmp") / ("orbit-tty-" + lease)
    if action == "detach":
        # Resolve the PID only while the supervisor still owns the lease.
        try:
            fd = os.open(state, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return 0
        with os.fdopen(fd, "r") as f:
            mode = os.fstat(fd)
            if not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.getuid():
                return 2
            pid = int(f.read(16))
            if pid <= 1:
                return 2
            with contextlib.suppress(ProcessLookupError):
                handle = os.pidfd_open(pid)
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        signal.pidfd_send_signal(handle, signal.SIGTERM)
                finally:
                    os.close(handle)
        return 0
    if not os.isatty(0):
        return 2
    import attach

    fd = os.open(state, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, str(os.getpid()).encode("ascii"))
        child = os.fork()
        if child == 0:
            os.close(fd)
            try:
                os._exit(attach.main() or 0)
            except BaseException:  # noqa: BLE001 - never fall back into the parent after fork
                os._exit(1)

        def stop(*_):
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, signal.SIGTERM)
            signal.alarm(2)

        def force(*_):
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)

        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, stop)
        signal.signal(signal.SIGALRM, force)
        result = os.waitpid(child, 0)
        signal.alarm(0)
        return os.waitstatus_to_exitcode(result[1])
    finally:
        os.close(fd)
        state.unlink(missing_ok=True)


def main():
    if os.getuid() != 32271 or len(sys.argv) != 2:
        return 2
    os.umask(0o077)
    action = sys.argv[1]
    if action == "relay":
        relay()
        return 0
    if action in ("attach", "detach"):
        return console(action)
    if action not in ("demo", "native", "deepseek") or os.isatty(0):
        return 2
    if action == "demo" and {n for _, n in socket.if_nameindex()} != {"lo"}:
        return 2
    import gateway

    sys.argv = ["gateway.py", "--managed", "--" + action]
    return gateway.main(managed_listener=lambda _: contextlib.nullcontext())


if __name__ == "__main__":
    raise SystemExit(main())
