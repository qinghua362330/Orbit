"""Exercise the installed Rust PTY host with a temporary vm.py, never SSH."""

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from collections import deque
from contextlib import closing, nullcontext
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))
import tui
from wsproto import ConnectionType, WSConnection
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Ping,
    Pong,
    RejectConnection,
    Request,
    TextMessage,
)

import worker as console

FIXTURE = r"""
import fcntl, json, os, signal, sys, termios, time, tty
from pathlib import Path

assert sys.argv[1:] == ["attach"] and sys.dont_write_bytecode
assert sys.flags.isolated
assert os.getcwd() == os.path.dirname(os.path.realpath(__file__))
assert os.environ["SLOT_INSTANCE"] == "slot2"
assert "ANTHROPIC_API_KEY" not in os.environ
assert all(os.isatty(fd) for fd in (0,1,2))
assert os.getpid() == os.getsid(0)
fcntl.ioctl(0, termios.TIOCSCTTY, 0)
assert os.tcgetpgrp(0) == os.getpgrp()
Path("host.pid").write_text(str(os.getppid()))
tty.setraw(0)
def announce():
    rows,cols = termios.tcgetwinsize(0)
    os.write(1, json.dumps(dict(cols=cols, rows=rows,pid=os.getpid())).encode()+b"\n")
announce()
while True:
    data=os.read(0,32768)
    if not data or data==b"exit":sys.exit(7)
    if data==b"ticker":
        for _ in range(150):
            os.write(1,b".")
            time.sleep(.02)
        sys.exit(8)
    elif data==b"size":
        announce()
    elif data==b"pause":
        os.write(1,b"paused")
        time.sleep(8)
    elif data==b"descendant":
        if not os.fork():
            signal.signal(signal.SIGHUP,signal.SIG_IGN)
            signal.signal(signal.SIGTERM,signal.SIG_IGN)
            with open("descendant","wb",buffering=0) as marker:
                for _ in range(400):
                    marker.write(b"x")
                    time.sleep(.02)
            os._exit(0)
        while not Path("descendant").exists():
            time.sleep(.01)
        sys.exit(9)
    else:
        os.write(2,data)
"""


class Handler(BaseHTTPRequestHandler):
    # Authentication is tested at the console layer. Never connect this handler
    # to a real launcher. Its only target is the synthetic fixture above.
    rbufsize = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        try:
            tui.serve_terminal(self, *self.server.dimensions)
        except Exception as exc:  # noqa: BLE001 - surface any HTTP thread failure
            self.server.failure = type(exc).__name__
        finally:
            self.server.done.set()


class Client:
    def __init__(self, port, target="/terminal", origin=None):
        self.ws = WSConnection(ConnectionType.CLIENT)
        self.pending = deque()
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=4)
        headers = [(b"origin", origin.encode())] if origin else []
        self.send(
            Request(host=f"127.0.0.1:{port}", target=target, extra_headers=headers)
        )

    def close(self):
        self.sock.close()

    def send(self, event):
        self.sock.sendall(self.ws.send(event))

    def command(self, **message):
        self.send(TextMessage(data=json.dumps(message, ensure_ascii=False)))

    def receive(self):
        while not self.pending:
            raw = self.sock.recv(65536)
            if not raw:
                raise AssertionError("Unexpected EOF")
            self.ws.receive_data(raw)
            self.pending.extend(self.ws.events())
        return self.pending.popleft()

    def binary(self, *, size=None):
        data = bytearray()
        while len(data) < size if size is not None else not data.endswith(b"\n"):
            event = self.receive()
            if not isinstance(event, BytesMessage):
                raise AssertionError(type(event).__name__)  # noqa: TRY004 - protocol assertion
            data.extend(event.data)
        return bytes(data)


class TestTui(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        folder = root / "terminal"
        folder.mkdir()
        self.folder = folder
        self.host = root / "bin" / "kin-terminal-host"
        self.host.parent.mkdir()
        shutil.copy(tui.vm.BASE.parent / "bin" / self.host.name, self.host)
        (folder / "vm.py").write_text(FIXTURE, encoding="utf8")
        self.enterContext(patch.object(tui.vm, "BASE", folder))
        self.enterContext(patch.object(tui.vm, "STATE", folder))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.dimensions = ("slot2", 105, 35)
        self.server.done = threading.Event()
        self.server.failure = None
        self.port = self.server.server_port
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self.thread.start()
        self.addCleanup(self.thread.join, 1)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.pid = None
        self.host_pid = None

    def open(self):
        self.client = Client(self.port)
        self.addCleanup(self.finished)
        self.addCleanup(self.client.close)
        self.assertIsInstance(self.client.receive(), AcceptConnection)
        msg = json.loads(self.client.binary())
        self.pid = msg.pop("pid")
        self.host_pid = int((self.folder / "host.pid").read_text())
        self.assertNotEqual(self.host_pid, os.getpid())
        self.assertEqual(msg, {"cols": 105, "rows": 35})
        return self.client

    def finished(self):
        self.assertTrue(self.server.done.wait(4), "Handler still running")
        self.assertIsNone(self.server.failure)
        if self.pid is not None:
            # The handler must both terminate and reap its own child.
            with self.assertRaises(ProcessLookupError):
                os.kill(self.pid, 0)
        if self.host_pid is not None:
            with self.assertRaises(ProcessLookupError):
                os.kill(self.host_pid, 0)

    def test_data_resize_ping_and_process_exit(self):
        c = self.open()
        c.command(t="ping")
        self.assertEqual(json.loads(c.receive().data), {"t": "pong"})
        c.send(Ping(payload=b"abc"))
        self.assertEqual(c.receive(), Pong(payload=b"abc"))
        c.command(t="r", c=151, r=56)
        c.command(t="d", d="size")
        self.assertEqual(
            json.loads(c.binary()), {"cols": 151, "rows": 56, "pid": self.pid}
        )
        c.send(TextMessage(data='{"t":"d",', message_finished=False))
        c.send(TextMessage(data='"d":"原版终端"}'))
        text = "原版终端".encode()
        self.assertEqual(c.binary(size=len(text)), text)
        c.command(t="d", d="exit")
        self.assertEqual(json.loads(c.receive().data), {"t": "exit", "code": 7})
        self.assertEqual(c.receive().code, 1000)

    def test_nonblocking_bulk_paste(self):
        c = self.open()
        payload = "abc中文_" * 5000
        c.command(t="d", d=payload)
        self.assertEqual(c.binary(size=len(payload.encode())), payload.encode())
        c.send(CloseConnection(code=1000))
        self.assertEqual(c.receive().code, 1000)

    def test_disconnect_cleans_up(self):
        self.open().close()

    def test_rust_is_the_pty_parent_and_handles_termination(self):
        spawn = tui.subprocess.Popen
        launched = []

        def record(*args, **kwargs):
            proc = spawn(*args, **kwargs)
            launched.append(proc)
            return proc

        with patch.object(tui.subprocess, "Popen", side_effect=record):
            c = self.open()
        (host,) = launched
        self.assertEqual(host.pid, self.host_pid)
        self.assertEqual(host.args, [str(self.host), "105", "35", "1800000"])
        self.assertEqual(os.getsid(host.pid), host.pid)
        host.terminate()
        self.assertEqual(c.receive().code, 1001)

    def test_exited_leader_does_not_leave_a_stubborn_slave_open(self):
        c = self.open()
        c.command(t="d", d="descendant")
        self.assertEqual(json.loads(c.receive().data), {"t": "exit", "code": 9})
        self.assertEqual(c.receive().code, 1000)
        marker = self.folder / "descendant"
        size = marker.stat().st_size
        time.sleep(0.15)
        self.assertEqual(marker.stat().st_size, size)

    def test_stalled_pty_input_is_bounded(self):
        c = self.open()
        c.command(t="d", d="pause")
        self.assertEqual(c.binary(size=6), b"paused")
        for _ in range(5):
            c.command(t="d", d="x" * 65000)
        self.assertEqual(c.receive().code, 1009)

    def test_no_python_fallback_without_the_installed_host(self):
        self.host.rename(self.host.with_name("unavailable"))
        with patch.object(tui.subprocess, "Popen") as launch:
            with closing(Client(self.port)) as c:
                reply = c.receive()
                self.assertIsInstance(reply, RejectConnection)
                self.assertEqual(reply.status_code, 503)
            launch.assert_not_called()
        self.assertFalse((self.folder / "host.pid").exists())

    def test_browser_cannot_override_attachment(self):
        c = self.open()
        c.command(t="d", d="text", command="ignored", env={})
        self.assertEqual(c.receive().code, 1008)

    def test_rust_rejects_extra_arguments_and_invalid_slots_before_spawn(self):
        # Even a caller bypassing the HTTP validation cannot supply a command.
        with (
            socket.create_server(("127.0.0.1", 0)) as listener,
            socket.create_connection(listener.getsockname(), timeout=4),
        ):
            conn, _ = listener.accept()
            with conn:
                for instance, extra in (("slot2", ["ignored"]), ("slot0", [])):
                    result = tui.subprocess.run(
                        [str(self.host), "80", "24", "1200", *extra],
                        cwd=self.folder,
                        env={
                            "SLOT_INSTANCE": instance,
                            "SLOT_VM_HOME": str(self.folder),
                            "HOME": str(self.folder),
                        },
                        stdin=conn,
                        capture_output=True,
                        timeout=4,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(result.stdout or result.stderr)
                    self.assertFalse((self.folder / "host.pid").exists())

    def test_binary_input_is_rejected(self):
        c = self.open()
        c.send(BytesMessage(data=b"no"))
        self.assertEqual(c.receive().code, 1003)

    def test_idle_timeout(self):
        with patch.object(tui, "IDLE_SECONDS", 1.2):
            c = self.open()
            c.command(t="d", d="ok")
            self.assertEqual(c.binary(size=2), b"ok")
            self.assertEqual(json.loads(c.receive().data)["t"], "error")
            self.assertEqual(c.receive().code, 1001)

    def test_continuous_pty_output_does_not_extend_idle_timeout(self):
        with patch.object(tui, "IDLE_SECONDS", 1.2):
            c = self.open()
            c.command(t="d", d="ticker")
            progress = bytearray()
            while isinstance(event := c.receive(), BytesMessage):
                progress.extend(event.data)
            self.assertGreater(len(progress), 1)
            self.assertLess(len(progress), 150)
            self.assertEqual(json.loads(event.data)["t"], "error")
            self.assertEqual(c.receive().code, 1001)

    def test_invalid_resize(self):
        c = self.open()
        c.command(t="r", c=True, r=30)
        self.assertEqual(c.receive().code, 1008)

    def test_unsupported_command(self):
        c = self.open()
        c.command(t="unknown")
        self.assertEqual(c.receive().code, 1008)

    def test_oversized_fragmented_json(self):
        c = self.open()
        c.send(TextMessage(data=" " * 40000, message_finished=False))
        c.send(TextMessage(data=" " * 30000))
        self.assertEqual(c.receive().code, 1009)

    def test_admin_ticket_origin_binding_and_single_use(self):
        fleet = tui.fleet.Fleet(tui.vm.STATE / "registry")
        fleet.add("A", "demo", start=False)
        machine = fleet.add("B", "demo", start=False)
        machine.state, machine.since = "ready", 1234
        self.enterContext(
            patch.object(machine, "connection", side_effect=lambda: nullcontext(None))
        )
        host = console.Server(fleet, 0)
        thread = threading.Thread(
            target=host.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(host.server_close)
        self.addCleanup(host.shutdown)
        origin = "http://" + host.permit

        def ticket():
            with closing(
                HTTPConnection("127.0.0.1", host.server_port, timeout=4)
            ) as http:
                http.request(
                    "POST",
                    "/control/slots/slot2/ticket",
                    b"{}",
                    {"X-Slot-Admin": host.token},
                )
                with http.getresponse() as reply:
                    self.assertEqual(reply.status, 200)
                    return json.load(reply)["ticket"]

        def open_link(token, slot="slot2", source=origin):
            path = f"/terminal/{slot}?ticket={token}&cols=91&rows=22"
            return closing(Client(host.server_port, path, source))

        def denied(token, slot="slot2", source=origin):
            with open_link(token, slot, source) as c:
                reply = c.receive()
                self.assertIsInstance(reply, RejectConnection)
                self.assertEqual(reply.status_code, 403)

        with patch.object(tui.subprocess, "Popen") as launch:
            denied(ticket(), source=None)
            denied(ticket(), source="https://external.invalid")
            denied(ticket(), slot="slot")
            old = ticket()
            machine.since += 1
            denied(old)
            launch.assert_not_called()
        current = ticket()
        with open_link(current) as c:
            self.assertIsInstance(c.receive(), AcceptConnection)
            msg = json.loads(c.binary())
            self.assertEqual((msg["cols"], msg["rows"]), (91, 22))
            c.command(t="d", d="exit")
            self.assertEqual(json.loads(c.receive().data)["code"], 7)
            self.assertEqual(c.receive().code, 1000)
        denied(current)

    def test_bad_handshake_and_size_do_not_spawn(self):
        with patch.object(tui.subprocess, "Popen") as launch:
            with socket.create_connection(("127.0.0.1", self.port), timeout=3) as conn:
                conn.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                self.assertIn(b" 400 ", conn.recv(256))
            for dimensions in [
                ("invalid", 80, 20),
                ("slot2", 9999, 24),
                ("slot2", 80, 0),
            ]:
                self.server.dimensions = dimensions
                c = Client(self.port)
                try:
                    self.assertIn(b" 400 ", c.sock.recv(256))
                finally:
                    c.close()
            launch.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
