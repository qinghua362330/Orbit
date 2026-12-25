"""Short-lived HTTP/1.1 connections to one generation of one SSH forward."""

import contextlib
import http.client
import select
import threading
import time
from collections import deque

MAX_IDLE = 4
IDLE_SECONDS = 10
CONNECT_SECONDS = 3
CONTROL_SECONDS = 195
RESPONSE_SECONDS = 975
INFERENCE = ("/v1/messages", "/v1/chat/completions", "/v1/responses")


def _healthy(conn):
    # Nothing should arrive on an idle, non-pipelined connection. A readable
    # socket means EOF, a reset or unexpected bytes from the previous response.
    sock = conn.sock
    if sock is None:
        return False
    try:
        readable, _, errors = select.select([sock], [], [sock], 0)
        return not readable and not errors
    except (OSError, ValueError):
        return False


class GuestPool:
    """Bound idle connections, not in-flight streams. Never queue behind SSE."""

    def __init__(self, port, process, since, exited):
        if type(port) is not int or not 1 <= port <= 65535:
            # HTTPConnection would otherwise default a missing port to 80.
            raise http.client.NotConnected()
        self.port = port
        self.process = process
        self.since = since
        self._exited = exited
        self._lock = threading.Lock()
        self._idle = deque()
        self._timer = None
        self._closed = False

    def matches(self, port, process, since):
        return self.port == port and self.process is process and self.since == since

    def close(self):
        # Borrowers own their sockets exclusively until the response finishes.
        # Retire the pool immediately; late returns will close rather than park.
        with self._lock:
            self._closed = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            while self._idle:
                self._idle.popleft()[1].close()

    def _trim(self):
        now = time.monotonic()
        while self._idle and self._idle[0][0] <= now:
            self._idle.popleft()[1].close()

    def _schedule(self):
        # At most one timer per pool, even for rapid sequential requests.
        if self._idle and self._timer is None:
            delay = max(0, self._idle[0][0] - time.monotonic())
            self._timer = threading.Timer(delay, self._expire)
            self._timer.daemon = True
            self._timer.start()

    def _expire(self):
        with self._lock:
            self._timer = None
            self._trim()
            self._schedule()

    def _borrow(self):
        with self._lock:
            if self._closed:
                raise http.client.NotConnected()
            self._trim()
            while self._idle:
                _, conn = self._idle.pop()
                if _healthy(conn):
                    return conn
                conn.close()
        # Connect outside the pool lock. Explicitly disallow implicit reconnects.
        conn = self._connection()
        conn.auto_open = False
        return conn

    def _connection(self):
        return http.client.HTTPConnection(
            "127.0.0.1", self.port, timeout=CONNECT_SECONDS
        )

    def _park(self, conn):
        with self._lock:
            self._trim()
            if self._closed or len(self._idle) >= MAX_IDLE:
                return False
            self._idle.append((time.monotonic() + IDLE_SECONDS, conn))
            self._schedule()
            return True

    @contextlib.contextmanager
    def response(self, method, target, body, headers):
        conn = self._borrow()
        try:
            if conn.sock is None:
                conn.connect()
                # If SSH exited during connect, the port may have been reused.
                # Never send the guest key before rechecking the original child.
                if self._closed or self._exited(self.process):
                    raise http.client.NotConnected()
            # A pooled connection can alternate between inference and admin
            # traffic. Set the bound on every lease, not just at connect time.
            inference = method == "POST" and target.partition("?")[0] in INFERENCE
            conn.sock.settimeout(RESPONSE_SECONDS if inference else CONTROL_SECONDS)
            # Exactly one attempt. A stale tunnel may disappear *after* the
            # initial readiness check; even a missing reply can mean a billed POST.
            conn.request(method, target, body, headers)
            with conn.getresponse() as response:
                lengths = response.headers.get_all("Content-Length", [])
                encodings = response.headers.get_all("Transfer-Encoding", [])
                if (
                    len(lengths) > 1
                    or (lengths and not (lengths[0].isascii() and lengths[0].isdigit()))
                    or (
                        encodings
                        and (len(encodings) != 1 or lengths or not response.chunked)
                    )
                ):
                    raise http.client.HTTPException("Invalid guest response framing")
                yield response
                # isclosed() means the HTTP reader reached EOF, whereas closed
                # means someone explicitly discarded it. Check before __exit__:
                # read1() also reports EOF on a truncated Content-Length.
                complete = (
                    response.version == 11
                    and not response.will_close
                    and not response.closed
                    and response.isclosed()
                    and (
                        (response.chunked and response.chunk_left is None)
                        or (not response.chunked and response.length == 0)
                    )
                )
            if complete and self._park(conn):
                conn = None
        finally:
            if conn is not None:
                conn.close()
