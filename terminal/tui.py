"""Hand one pre-authorized loopback WebSocket to the Rust terminal host.

The console validates the origin and consumes its slot-bound ticket first.
Only framed terminal input and dimensions go to the PTY. No startup command,
environment override, credential or file path is accepted from the browser.
"""

import base64
import contextlib
import os
import subprocess
import sys
from pathlib import Path

import fleet
import vm

sys.path.insert(0, str(Path(__file__).resolve().parent / "vendor"))
import h11
from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, CloseConnection, Request
from wsproto.utilities import ProtocolError

IDLE_SECONDS = 30 * 60


def _size(cols, rows):
    if (
        type(cols) is not int
        or type(rows) is not int
        or not (2 <= cols <= 500 and 1 <= rows <= 250)
    ):
        raise ValueError("Invalid size")


def _handshake(handler):
    """Feed only upgrade headers to wsproto. Never retain the ticket URL."""
    if handler.command != "GET" or handler.request_version != "HTTP/1.1":
        raise ValueError
    if "Transfer-Encoding" in handler.headers or handler.headers.get_all(
        "Content-Length", []
    ) not in ([], ["0"]):
        raise ValueError
    headers = []
    for field in (
        "Host",
        "Connection",
        "Upgrade",
        "Sec-WebSocket-Version",
        "Sec-WebSocket-Key",
    ):
        values = handler.headers.get_all(field, [])
        if len(values) != 1:
            raise ValueError
        headers.append((field.encode("ascii"), values[0].encode("ascii")))
    if len(base64.b64decode(handler.headers["Sec-WebSocket-Key"], validate=True)) != 16:
        raise ValueError
    ws = WSConnection(ConnectionType.SERVER)
    ws.initiate_upgrade_connection(headers, b"/")
    if not isinstance(next(ws.events(), None), Request):
        raise ValueError  # noqa: TRY004 - malformed wire handshake
    return ws, ws.send(AcceptConnection())


def serve_terminal(handler, instance: str, cols: int, rows: int):
    """Run synchronously in the authenticated HTTP request's own thread."""
    handler.close_connection = True
    try:
        if not isinstance(instance, str) or not fleet.ID.fullmatch(instance):
            raise ValueError
        _size(cols, rows)
        ws, accept = _handshake(handler)
    except (ValueError, ProtocolError, h11.ProtocolError):
        handler.send_error(400, "Invalid terminal request")
        return

    host = vm.BASE.parent / "bin" / "kin-terminal-host"
    if host.is_symlink() or not host.is_file() or not os.access(host, os.X_OK):
        handler.send_error(503, "Terminal unavailable")
        return

    # rbufsize = 0 in the HTTP worker: no early WebSocket frame is left in a
    # Python read buffer. The upgraded socket is the Rust host's sole input FD.
    sock = handler.connection
    sock.settimeout(5)
    handler.sent = True
    try:
        sock.sendall(accept)
        proc = subprocess.Popen(
            [str(host), str(cols), str(rows), str(int(IDLE_SECONDS * 1000))],
            stdin=sock,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            cwd=vm.BASE,
            env=fleet.slot_env(instance),
        )
    except OSError:
        with contextlib.suppress(OSError, ProtocolError):
            sock.sendall(
                ws.send(CloseConnection(code=1011, reason="Terminal unavailable"))
            )
        return
    try:
        # Keep the slot's active connection lease until Rust has reaped SSH.
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if os.path.lexists(vm.STATE / "cluster.json"):
            from cluster_engine import release_pty

            release_pty(vm.STATE, instance, proc.pid)
