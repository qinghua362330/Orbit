"""Short-lived HTTP/1.1 connections to one generation of one SSH forward."""

import contextlib
import http.client
import re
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
SHORT_GET = re.compile(
    r"/v1/(?:usage\?request_id=req_[a-f0-9]{32}&limit=1"
    r"|overview\?limit=0(?:&since_ms=[0-9]{1,16})?"
    r"|models|quota|telemetry)"
)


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
        self._available = threading.Condition(self._lock)
        self.short_get_wait = 0
        self._hot_reads = 0
        self._waiting = False
        self._idle = deque()
        self._timer = None
        self._timer_due = 0
        self._timer_id = 0
        self._closed = False

    def matches(self, port, process, since):
        return self.port == port and self.process is process and self.since == since

    @contextlib.contextmanager
    def _edit_idle(self):
        # Detach at most MAX_IDLE connections under the lock. Reap them in
        # the same thread, without blocking another borrower on a child wait.
        retired = []
        try:
            with self._lock:
                yield retired
        finally:
            for conn in retired:
                # A stale peer cannot invalidate a different, newly parked lease.
                with contextlib.suppress(OSError):
                    conn.close()

    def close(self):
        # Borrowers own their sockets exclusively until the response finishes.
        # Retire the pool immediately; late returns will close rather than park.
        with self._edit_idle() as retired:
            self._closed = True
            self._available.notify_all()
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            while self._idle:
                retired.append(self._idle.popleft()[1])

    def _trim(self, retired, *, parking=False):
        now = time.monotonic()
        while self._idle:
            end, conn, last_end = self._idle[0]
            if end > now:
                return end
            # Only the newest idle connection gets extra time. A new return
            # supersedes it immediately, without extending the other leases.
            if (
                not parking
                and len(self._idle) == 1
                and last_end > now
                and _healthy(conn)
            ):
                return last_end
            self._idle.popleft()
            retired.append(conn)
        return None

    def _schedule(self, deadline):
        if deadline is None:
            return
        # Retain an earlier wakeup, but never leave an ordinary lease behind
        # a long timer scheduled for a previously idle KVM channel.
        if self._timer is not None:
            if self._timer_due <= deadline:
                return
            self._timer.cancel()
        self._timer_due = deadline
        self._timer_id += 1
        delay = max(0, deadline - time.monotonic())
        self._timer = threading.Timer(delay, self._expire, (self._timer_id,))
        self._timer.daemon = True
        self._timer.start()

    def _expire(self, timer_id):
        with self._edit_idle() as retired:
            # cancel() cannot stop a callback already waiting for this lock.
            if self._timer is None or self._timer_id != timer_id:
                return
            self._timer = None
            self._schedule(self._trim(retired))

    def _borrow(self, *, inference=False):
        with self._edit_idle() as retired:
            # A receipt, model list or periodic panel read can briefly
            # borrow the only warm relay just as a user submits a prompt.
            # Only one POST may wait, never for a stream or a cold connect.
            if (
                inference
                and self._hot_reads
                and not self._idle
                and not self._waiting
                and not self._closed
            ):
                self._waiting = True
                try:
                    self._available.wait_for(
                        lambda: self._idle or not self._hot_reads or self._closed,
                        timeout=self.short_get_wait,
                    )
                finally:
                    self._waiting = False
            if self._closed:
                raise http.client.NotConnected()
            self._trim(retired)
            while self._idle:
                _, conn, last_end = self._idle.pop()
                if _healthy(conn):
                    break
                retired.append(conn)
            else:
                conn = None
        if conn is not None:
            # A child wait can outlast the remaining idle budget or reveal EOF.
            if not retired or (time.monotonic() < last_end and _healthy(conn)):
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

    def _request_headers(self, headers):
        return headers

    def _last_idle_seconds(self, conn, response):
        return IDLE_SECONDS

    def _park(self, conn, response):
        with self._edit_idle() as retired:
            self._trim(retired, parking=True)
            if self._closed or len(self._idle) >= MAX_IDLE:
                return False
            if self._idle:
                # A superseded lease stays short, even if the newest socket is
                # borrowed or closed before the next expiry timer fires.
                end, previous, _ = self._idle[-1]
                self._idle[-1] = (end, previous, end)
            # Reserve a longer lease only for a socket we will actually park.
            last_idle_seconds = self._last_idle_seconds(conn, response)
            now = time.monotonic()
            self._idle.append((now + IDLE_SECONDS, conn, now + last_idle_seconds))
            self._schedule(self._idle[0][0])
            if self._waiting:
                self._available.notify()
            return True

    @contextlib.contextmanager
    def response(
        self, method, target, body, headers, *, control_timeout=CONTROL_SECONDS
    ):
        inference = method == "POST" and target.partition("?")[0] in INFERENCE
        conn = self._borrow(inference=inference)
        short_read = False
        try:
            if conn.sock is None:
                conn.connect()
            elif (
                self.short_get_wait and method == "GET" and SHORT_GET.fullmatch(target)
            ):
                with self._available:
                    self._hot_reads += 1
                    short_read = True
            # Recheck the original generation after connecting or retiring
            # stale peers, before sending the guest key on any lease.
            if self._closed or self._exited(self.process):
                raise http.client.NotConnected()
            # A pooled connection can alternate between inference and admin
            # traffic. Set the bound on every lease, not just at connect time.
            conn.sock.settimeout(RESPONSE_SECONDS if inference else control_timeout)
            # Exactly one attempt. A stale tunnel may disappear *after* the
            # initial readiness check; even a missing reply can mean a billed POST.
            conn.request(method, target, body, self._request_headers(headers))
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
            if complete and _healthy(conn) and self._park(conn, response):
                conn = None
        finally:
            if short_read:
                with self._available:
                    self._hot_reads -= 1
                    self._available.notify()
            if conn is not None:
                conn.close()
