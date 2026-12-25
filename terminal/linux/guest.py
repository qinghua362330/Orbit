"""Run the standard managed guest, plus one private Unix listener per container."""

import contextlib
import fcntl
import http.client
import json
import os
import re
import signal
import socket
import socketserver
import stat
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gateway import Handler
from gateway import main as gateway
from official import CLI_PLATFORM

RUNTIME = Path("/run/cc-slot")


class PrivateHandler(Handler):
    disable_nagle_algorithm = False


class Endpoint(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    request_queue_size = 64

    def finish_request(self, request, client_address):
        # Both transports share the original guest's lock, ledger, session
        # archive, admission checks and per-turn Rust supervisor.
        PrivateHandler(request, client_address, self.gateway)

    def handle_error(self, request, client_address):
        pass


@contextlib.contextmanager
def listener(server, folder=RUNTIME):
    target = folder / "http.sock"
    if os.path.lexists(target):
        previous = target.lstat()
        if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid != os.getuid():
            raise ValueError("Unexpected guest endpoint")
        target.unlink()
    with Endpoint(str(target), PrivateHandler) as endpoint:
        target.chmod(0o600)
        endpoint.gateway = server
        thread = threading.Thread(
            target=endpoint.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
        )
        thread.start()
        try:
            yield
        finally:
            endpoint.shutdown()
            thread.join()


def health():
    class Probe(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect(str(RUNTIME / "http.sock"))

    try:
        with contextlib.closing(Probe("localhost", timeout=2)) as conn:
            conn.request("GET", "/health")
            with conn.getresponse() as res:
                if res.status == 200 and json.loads(res.read(256))["status"] == "ok":
                    return 0
    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
        pass
    return 1


def host_present(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    return False


def interactive(start, *, folder=RUNTIME, host_uid=0):
    # Killing docker exec does not necessarily kill the process in a guest.
    # Never leave a CLI behind after the corresponding browser PTY goes away.
    name = os.environ.pop("KIN_PTY_LEASE", "")
    if not re.fullmatch("[0-9a-f]{32}", name):
        raise SystemExit("Missing terminal lease")
    path = folder / ("pty-" + name)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as lease:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != host_uid
            or st.st_nlink != 1
            or stat.S_IMODE(st.st_mode) != 0o444
            or not host_present(fd)
        ):
            raise SystemExit("Inactive terminal lease")
        path.unlink()
        pid = os.fork()
        if pid == 0:
            lease.close()
            return start()
        # The child shares the foreground TTY and manages Ctrl+C itself.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        closing = False

        def disconnect(*_):
            nonlocal closing
            closing = True

        signal.signal(signal.SIGTERM, disconnect)
        signal.signal(signal.SIGHUP, disconnect)
        deadline = None
        while True:
            # No other code waits for this child. Never signal a reused PID.
            child, status = os.waitpid(pid, os.WNOHANG)
            if child:
                return os.waitstatus_to_exitcode(status)
            if deadline is None and (closing or not host_present(fd)):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGTERM)
                deadline = time.monotonic() + 1.5
            if deadline is not None and time.monotonic() >= deadline:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                return 1
            time.sleep(0.1)


def main():
    os.umask(0o077)
    if os.getuid() != 32271 or CLI_PLATFORM != "linux-x64" or len(sys.argv) != 2:
        raise SystemExit(2)
    action = sys.argv[1]
    if action == "health":
        return health()
    if action == "attach":
        import attach

        return interactive(attach.main)
    if action not in ("native", "demo", "deepseek"):
        raise SystemExit(2)
    if action == "demo" and {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise SystemExit("Offline demo cannot have a network interface")
    mode = RUNTIME.lstat()
    if (
        not stat.S_ISDIR(mode.st_mode)
        or mode.st_uid != os.getuid()
        or stat.S_IMODE(mode.st_mode) != 0o700
    ):
        raise SystemExit("Invalid runtime directory")
    lock = os.open(
        RUNTIME / "instance.lock",
        os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise SystemExit("Invalid runtime lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Access keys cross stdin only, after the installed binary passed its pin.
        sys.argv = [sys.argv[0], "--managed", "--" + action]
        return gateway(managed_listener=listener)
    finally:
        os.close(lock)


if __name__ == "__main__":
    raise SystemExit(main())
