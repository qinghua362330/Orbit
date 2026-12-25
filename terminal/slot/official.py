"""Official CLI pins for ARM64 VMs and x86_64 Linux containers.

The digest comes from Anthropic's signed release manifest. The installer,
interactive terminal and API supervisor share this pin. A standalone test
gateway can still exercise a local development CLI.
"""

import hashlib
import os
import select
import stat
import sys
import threading
from pathlib import Path

CLI_VERSION = "2.1.357"
PINS = {
    "linux-arm64": (
        "24c6673a7169401174a57bda888e38ed27fa0d8823b6214db9c90d907b285754",
        350_676_552,
    ),
    "linux-x64": (
        "13a0a73b1ffac5dd027d6ae91715fe2d23f5c64d6a48ddf70b7012f9ece5dc62",
        326_443_696,
    ),
}
CLI_PLATFORM = (
    "linux-x64"
    if sys.platform == "linux" and os.uname().machine == "x86_64"
    else "linux-arm64"
)
CLI_SHA, CLI_SIZE = PINS[CLI_PLATFORM]
CLI_URL = f"https://downloads.claude.ai/claude-code-releases/{CLI_VERSION}/{CLI_PLATFORM}/claude"
CLI_PATH = Path("/home/slot/.local/bin/claude")


class IntegrityError(OSError):
    def __init__(self):
        super().__init__("Claude Code 原版校验失败，已阻止启动。")


def _identity(st):
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_uid != os.getuid()
        or st.st_nlink != 1
        or st.st_size != CLI_SIZE
        or not st.st_mode & stat.S_IXUSR
        or st.st_mode & (stat.S_ISUID | stat.S_ISGID | 0o022)
    ):
        raise IntegrityError
    return (st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns, st.st_mtime_ns)


def _watch(fd):
    # ext4 ctime can have coarser resolution than two rapid writes. Do not
    # cache a digest on metadata alone. Watch the opened inode, not its name.
    if sys.platform != "linux":
        return None
    import ctypes

    libc = ctypes.CDLL(None)
    watch = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    if watch < 0:
        return None
    # IN_MODIFY | IN_ATTRIB | IN_CLOSE_WRITE | IN_DELETE_SELF | IN_MOVE_SELF
    mask = 0x02 | 0x04 | 0x08 | 0x400 | 0x800
    if libc.inotify_add_watch(watch, f"/proc/self/fd/{fd}".encode(), mask) < 0:
        os.close(watch)
        return None
    return os.fdopen(watch, "rb", buffering=0)


def _changed(watch):
    poll = select.poll()
    poll.register(watch, select.POLLIN)
    return bool(poll.poll(0))


class OfficialCLI:
    """Hash once per file identity. Launch the very same opened file."""

    def __init__(self):
        self._lock = threading.Lock()
        self._verified = None
        self._watch = None

    def close(self):
        with self._lock:
            if self._watch is not None:
                self._watch.close()
                self._watch = None
            self._verified = None

    def _check(self, fd):
        before = _identity(os.fstat(fd))
        with self._lock:
            if self._watch is not None and (
                self._verified != before or _changed(self._watch)
            ):
                self._watch.close()
                self._watch = None
                self._verified = None
            if self._watch is None:
                # If the OS cannot provide a watch, always rehash instead.
                watch = _watch(fd)
                try:
                    with os.fdopen(fd, "rb", closefd=False) as handle:
                        actual = hashlib.file_digest(handle, "sha256").hexdigest()
                    if (
                        actual != CLI_SHA
                        or _identity(os.fstat(fd)) != before
                        or (watch is not None and _changed(watch))
                    ):
                        raise IntegrityError
                    os.lseek(fd, 0, os.SEEK_SET)
                except BaseException:
                    if watch is not None:
                        watch.close()
                    raise
                self._verified = before
                self._watch = watch
            if _identity(CLI_PATH.lstat()) != before:
                raise IntegrityError

    def open(self):
        # O_NONBLOCK prevents a substituted FIFO from hanging the worker.
        try:
            fd = os.open(CLI_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                self._check(fd)
                return os.fdopen(fd, "rb")
            except BaseException:
                os.close(fd)
                raise
        except OSError:
            raise IntegrityError from None

    def check(self):
        with self.open():
            pass

    def execute(self, args, env):
        # Debian supports fexecve for native ELF files. No PATH lookup or
        # re-opening by name is permitted between checking and executing.
        with self.open() as handle:
            os.execve(handle.fileno(), [str(CLI_PATH), *args], env)


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--version"]):
        raise SystemExit(2)
    try:
        OfficialCLI().execute(sys.argv[1:], {**os.environ, "DISABLE_AUTOUPDATER": "1"})
    except IntegrityError as exc:
        print("@slot:integrity-failed", flush=True)
        raise SystemExit(str(exc)) from None
