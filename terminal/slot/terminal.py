"""Thin owner of the Rust PTY supervisor and its private lifetime socket."""

import contextlib
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path

from official import CLI_PATH


def _helper():
    binary = Path(__file__).resolve().with_name("kin-terminal-guest")
    if sys.platform == "darwin" and not binary.exists():
        binary = binary.parents[2] / "bin" / "kin-terminal-guest-darwin"
    return binary


class _CliProcess:
    """The JSON pipes are inherited by Claude. Only its supervisor is waitable."""

    def __init__(self, runner, pid, cmd):
        self.pid = pid
        self.args = list(cmd)
        self.stdin = runner.stdin
        self.stdout = runner.stdout
        self.stderr = None
        self._runner = runner

    @property
    def returncode(self):
        return self._runner.returncode

    def poll(self):
        return self._runner.poll()

    def wait(self, timeout=None):
        return self._runner.wait(timeout=timeout)

    def communicate(self, input=None, timeout=None):
        return self._runner.communicate(input=input, timeout=timeout)


class Terminal:
    """Each instance owns one CLI group. Closing the socket requests full cleanup."""

    def __init__(self, cmd: list[str], cwd: str, env: dict, *, official=None):
        if (
            not cmd
            or not env.get("PATH")
            or cmd[0]
            != (
                str(CLI_PATH)
                if official is not None
                else shutil.which("claude", path=env["PATH"])
            )
        ):
            raise ValueError("Only the configured Claude Code executable is supported")
        self._lock = threading.Lock()
        self._closed = False
        self._runner = None
        self._control, child = socket.socketpair()
        try:
            with (
                child,
                (
                    official.open()
                    if official is not None
                    else contextlib.nullcontext()
                ) as checked,
            ):
                fd = child.fileno()
                pinned = [f"--cli-fd={checked.fileno()}"] if checked else []
                self._runner = subprocess.Popen(
                    [str(_helper()), str(fd), *pinned, *cmd[1:]],
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                    pass_fds=(fd, checked.fileno()) if checked else (fd,),
                    start_new_session=True,
                    close_fds=True,
                )
            self._control.settimeout(10)
            packet = bytearray()
            while len(packet) < 4:
                part = self._control.recv(4 - len(packet))
                if not part:
                    raise OSError("Rust terminal failed to launch Claude Code")
                packet.extend(part)
            pid = int.from_bytes(packet, "big")
            if pid <= 1 or pid == self._runner.pid:
                raise OSError("Invalid Claude Code process ID")
            self.process = _CliProcess(self._runner, pid, cmd)
        except BaseException:
            self.close()
            raise

    def interrupt(self) -> None:
        with self._lock:
            if not self._closed:
                with contextlib.suppress(OSError):
                    self._control.sendall(b"I")

    def close(self, *, idle=False) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if idle:
                with contextlib.suppress(OSError):
                    self._control.sendall(b"Q")
            self._control.close()
            runner = self._runner
            if runner is None:
                return
            try:
                runner.wait(timeout=3)
            except subprocess.TimeoutExpired:
                # Only use this last resort if the supervisor is unresponsive.
                if hasattr(self, "process") and runner.poll() is None:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.kill(self.process.pid, signal.SIGKILL)
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(self.process.pid, signal.SIGKILL)
                runner.kill()
                runner.wait(timeout=2)
            finally:
                for pipe in (runner.stdin, runner.stdout):
                    with contextlib.suppress(OSError):
                        pipe.close()
