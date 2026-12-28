"""Exercise HTTP/1.1 framing on loopback only. Never contact a model."""

import gzip
import random
import socket
import ssl
import threading
import unittest
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from orbit_transport import OrbitTransport, _reply_fields

KEY = "sk-vm-" + "0" * 64
SESSION = "01234567-89ab-cdef-0123-456789abcdef"
REQUEST = "req_" + "1" * 32


class TimingHeaderTests(unittest.TestCase):
    def test_preclaim_id_is_not_a_success_receipt(self):
        value = "pre_" + "f" * 32
        headers = Message()
        headers["X-Request-ID"] = value
        self.assertNotIn("x-request-id", _reply_fields(headers, status=409)[0])
        headers["X-Should-Retry"] = "false"
        for code in (409, 410):
            fields, timing, edge = _reply_fields(headers, status=code)
            self.assertEqual(fields["x-request-id"], value)
            self.assertEqual((timing, edge), ({}, {}))
        for code in (200, 400, 401, 500):
            self.assertNotIn("x-request-id", _reply_fields(headers, status=code)[0])
        headers["X-Request-ID"] = value
        self.assertNotIn("x-request-id", _reply_fields(headers, status=409)[0])
        del headers["X-Request-ID"]
        headers["X-Request-ID"] = value + "-private"
        self.assertNotIn("x-request-id", _reply_fields(headers, status=410)[0])

    def test_only_known_numeric_gateway_metrics_reach_headers_and_report(self):
        names = (
            "orbit-policy",
            "orbit-egress",
            "orbit-reserve",
            "orbit-worker",
            "orbit-queue",
            "orbit-body",
            "orbit-admission",
            "orbit-ingress",
        )
        headers = Message()
        headers["Server-Timing"] = ", ".join(
            f"{name.upper()};dur={i}" for i, name in enumerate(names)
        )
        headers["Server-Timing"] = (
            "orbit-private-fixture;dur=88, orbit-worker-extra;dur=77, other;dur=66"
        )
        fields, report, _ = _reply_fields(headers)
        self.assertEqual(report, {name: i for i, name in enumerate(names)})
        self.assertEqual(
            fields["server-timing"],
            ", ".join(f"{name};dur={i}" for i, name in enumerate(names)),
        )


class LoopbackSocket(socket.socket):
    def pending(self):
        return 0


class Peer(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        except ConnectionResetError:
            # The client intentionally abandons an error or oversized body.
            pass

    def log_message(self, *_):
        pass

    def do_POST(self):
        data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.calls.append((self.command, self.path, self.headers, data))
        try:
            self.server.reply(self)
        except OSError:
            self.close_connection = True

    do_GET = do_POST

    def fixed(self, data=b"{}", status=200):
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.peer = ThreadingHTTPServer(("127.0.0.1", 0), Peer)
        self.peer.calls = []
        self.peer.reply = lambda h: h.fixed()
        thread = threading.Thread(
            target=self.peer.serve_forever, args=(0.01,), daemon=True
        )
        thread.start()
        self.addCleanup(self.peer.server_close)
        self.addCleanup(self.peer.shutdown)
        self.client = OrbitTransport(
            f"https://127.0.0.1:{self.peer.server_port}/orbit/", KEY, timeout=3
        )
        self.addCleanup(self.client.close)

        def wrap(sock, *, server_hostname):
            self.assertEqual(server_hostname, "127.0.0.1")
            self.assertEqual(self.client._tls.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(self.client._tls.check_hostname)
            self.assertEqual(sock.getpeername(), self.peer.server_address)
            return LoopbackSocket(fileno=sock.detach())

        tls = patch.object(self.client._tls, "wrap_socket", side_effect=wrap)
        self.handshake = tls.start()
        self.addCleanup(tls.stop)
        self.heads = []
        self.chunks = []

    def send(self, data=b"{}", headers=None, **options):
        return self.client.stream(
            data,
            headers or {},
            lambda code, h: self.heads.append((code, h)),
            self.chunks.append,
            **options,
        )

    def test_preconnect_then_catalog_and_live_partial_chunk_on_one_connection(self):
        permit = threading.Event()
        first = b"data: x\n\n"
        last = b"data: y\n\n"

        def reply(peer):
            if peer.command == "GET":
                return peer.fixed(b'{"data":[]}')
            peer.send_response(200)
            peer.send_header("Transfer-Encoding", "chunked")
            peer.send_header("Content-Type", "text/event-stream; charset=utf-8")
            peer.send_header("X-Request-ID", REQUEST)
            peer.send_header("X-Session-ID", SESSION)
            peer.send_header("X-Orbit-History", "warm")
            peer.send_header("Set-Cookie", "hidden")
            peer.send_header(
                "Server-Timing",
                "orbit-worker;dur=14.25, orbit-queue;dur=0, other;dur=1",
            )
            peer.send_header(
                "X-Orbit-Edge-Timing", "request_s=0.127, upstream_s=0.087, connect_s=0"
            )
            peer.end_headers()
            # One HTTP chunk spans both SSE events. The second part cannot
            # arrive until the client has consumed and delivered the first.
            peer.wfile.write(b"%x\r\n" % (len(first + last)) + first)
            if permit.wait(2):
                peer.wfile.write(last + b"\r\n0\r\n\r\n")
            else:
                peer.close_connection = True

        self.peer.reply = reply
        cold = self.client.preconnect()
        self.assertFalse(cold["reused_tls"])
        self.assertFalse(self.peer.calls)
        self.assertTrue(self.client.warm_catalog()["reused_tls"])

        def got(chunk):
            self.assertTrue(self.heads)
            self.chunks.append(chunk)
            if b"".join(self.chunks) == first:
                permit.set()

        stats = self.client.stream(
            b"{}",
            {},
            lambda code, h: self.heads.append((code, h)),
            got,
            query="beta=true",
        )
        self.assertTrue(permit.is_set())
        self.assertEqual(b"".join(self.chunks), first + last)
        self.assertEqual(self.handshake.call_count, 1)
        self.assertEqual(
            [(m, p) for m, p, _, _ in self.peer.calls],
            [("GET", "/orbit/v1/models"), ("POST", "/orbit/v1/messages?beta=true")],
        )
        self.assertTrue(all(h["x-api-key"] == KEY for _, _, h, _ in self.peer.calls))
        self.assertEqual(stats["server"], {"orbit-worker": 14.25, "orbit-queue": 0})
        self.assertEqual(
            stats["edge"], {"request_ms": 127, "upstream_ms": 87, "connect_ms": 0}
        )
        self.assertNotIn(SESSION, str(stats))
        self.assertNotIn(REQUEST, str(stats))
        self.assertEqual(self.heads[0][1]["x-orbit-history"], "warm")
        self.assertEqual(self.heads[0][1]["x-session-id"], SESSION)
        self.assertEqual(self.heads[0][1]["x-request-id"], REQUEST)
        self.assertNotIn("hidden", str(self.heads))
        self.assertTrue(stats["reused_tls"])
        for field in ("dns_ms", "tcp_ms", "tls_ms"):
            self.assertGreaterEqual(cold[field], 0)
            self.assertEqual(stats[field], 0)
        points = [
            stats[k]
            for k in ("flushed_ms", "client_headers_ms", "first_chunk_ms", "end_ms")
        ]
        self.assertEqual(points, sorted(points))

    def test_gzip_only_above_threshold_with_real_savings(self):
        for data, enabled, compressed in (
            (b"x" * 32768, True, False),
            (b"x" * 32769, True, True),
            (b"x" * 32769, False, False),
            (random.Random(7).randbytes(40000), True, False),
        ):
            stats = self.send(data, compress=enabled)
            _, _, h, wire = self.peer.calls[-1]
            self.assertEqual(h.get("content-encoding"), "gzip" if compressed else None)
            self.assertEqual(stats["sent_bytes"], len(wire))
            self.assertEqual(stats["request_bytes"], len(data))
            self.assertEqual(gzip.decompress(wire) if compressed else wire, data)
            self.assertEqual(int(h["content-length"]), len(wire))
        self.assertEqual(self.handshake.call_count, 1)

    def test_ticket_is_not_an_eof_but_stale_sockets_are_retired_before_post(self):
        self.client.preconnect()
        old = self.client._conn.sock
        with (
            patch("orbit_transport.select.select", return_value=([old], [], [])),
            patch.object(old, "recv", side_effect=ssl.SSLWantReadError),
        ):
            self.assertTrue(self.client.preconnect()["reused_tls"])
            self.assertEqual(old.gettimeout(), 3)
        with (
            patch("orbit_transport.select.select", return_value=([old], [], [])),
            patch.object(old, "recv", return_value=b""),
        ):
            self.assertFalse(self.send()["reused_tls"])
        self.assertEqual(self.handshake.call_count, 2)
        self.assertEqual(len(self.peer.calls), 1)
        self.assertEqual(old.fileno(), -1)

    def test_only_selected_headers_cross_the_boundary(self):
        def reply(peer):
            peer.send_response(200)
            for k, v in (
                ("X-Request-ID", REQUEST),
                ("X-Request-ID", "private"),
                ("X-Session-ID", "private"),
                (
                    "Server-Timing",
                    "orbit-queue;dur=0, orbit-queue;dur=2, orbit-a;dur=NaN",
                ),
                ("X-Orbit-Edge-Timing", "private_s=0, request_s=-1, connect_s=0.005"),
                ("X-Orbit-History", "private"),
                ("X-Should-Retry", "false"),
                ("Content-Length", "0"),
            ):
                peer.send_header(k, v)
            peer.end_headers()

        self.peer.reply = reply
        stats = self.send(
            headers={
                "Authorization": "private",
                "X-Api-Key": "private",
                "Cookie": "private",
                "x-orbit-edge-timing": "private",
                "X-Session-ID": "private",
                "Host": "private",
                "Content-Length": "777",
                "Content-Encoding": "gzip",
                "X-Claude-Code-Session-ID": SESSION,
                "Anthropic-Beta": "claude-code-20250219",
                "User-Agent": "claude-cli/2.1.357 (external, cli)",
            }
        )
        wire = self.peer.calls[-1][2]
        self.assertNotIn("private", str(wire))
        self.assertEqual(wire.get_all("x-api-key"), [KEY])
        self.assertEqual(wire["x-claude-code-session-id"], SESSION)
        self.assertEqual(wire["anthropic-beta"], "claude-code-20250219")
        self.assertEqual(wire["user-agent"], "claude-cli/2.1.357 (external, cli)")
        self.assertNotIn("private", str(self.heads))
        self.assertEqual(self.heads[0][1]["x-should-retry"], "false")
        self.assertEqual(stats["edge"], {"connect_ms": 5})
        self.assertEqual(stats["server"], {})
        self.assertIsNone(stats["first_chunk_ms"])

    def test_invalid_input_never_connects(self):
        for url in (
            "http://localhost",
            "https://name:pass@example.org",
            "https://example.org:0",
            "https://[::1]extra",
            "https://127.1",
            "https://x/v1/",
            "https://x/../a",
            "https://x/%2e%2e/",
            "https://x//",
            "https://x/#",
            "https://x/abc?beta=true",
            "https://x\\bad",
            "https://x\r\n",
            "https://x/ /",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                OrbitTransport(url, KEY)
        with self.assertRaises(ValueError):
            OrbitTransport("https://localhost", KEY + "\n")
        with self.assertRaises(ValueError):
            self.send(query="beta=true#extra")
        with self.assertRaises(ValueError):
            self.send(headers={"x-claude-code-session-id": "x\r\nCookie: x"})
        with self.assertRaises(ValueError):
            self.send(headers={"X-App": "cli", "x-app": "cli"})
        with self.assertRaises(ValueError):
            self.send(headers={"Anthropic-Beta": "sk-ant-other"})
        self.handshake.assert_not_called()

    def test_redirects_and_errors_never_expose_bodies_or_retry(self):
        for code in (302, 307, 401, 409, 429, 502):

            def reply(peer, status=code):
                peer.send_response(status)
                peer.send_header("Location", "https://private.invalid/" + KEY)
                peer.send_header("Retry-After", "5")
                peer.send_header("Content-Length", "7")
                peer.end_headers()
                peer.wfile.write(b"private")

            self.peer.reply = reply
            stats = self.send()
            self.assertEqual(stats["status"], code)
            self.assertFalse(stats["reused_tls"])
            self.assertEqual(self.heads[-1], (code, {"retry-after": "5"}))
            self.assertNotIn("private", str(stats))
        self.assertEqual(len(self.peer.calls), 6)
        self.assertEqual(self.chunks, [])

    def test_failed_framing_and_callbacks_close_without_replay_or_echo(self):
        for frame in (
            b"private\r\n",
            b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nx",
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n9\r\nx",
            b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nContent-Length: 0\r\n\r\n",
        ):

            def reply(peer, wire=frame):
                peer.wfile.write(wire)
                peer.close_connection = True

            self.peer.reply = reply
            with self.assertRaises(RuntimeError) as failure:
                self.send()
            self.assertIsNone(failure.exception.__context__)
            self.assertNotIn("private", str(failure.exception))
        self.peer.reply = lambda h: h.fixed()

        def interrupt(_):
            raise ValueError(KEY)

        with self.assertRaises(RuntimeError) as failure:
            self.client.stream(b"{}", {}, lambda *_: None, interrupt)
        self.assertIsNone(failure.exception.__context__)
        self.assertNotIn(KEY, str(failure.exception))
        self.assertEqual(len(self.peer.calls), 6)
        self.assertFalse(self.send()["reused_tls"])

    def test_catalog_requires_bounded_json_and_a_successful_status(self):
        for data, status in (
            (b"not JSON", 200),
            (b'{"data":{}}', 200),
            (b'{"data":[]}', 307),
            (b'{"data":[]}' + b" " * 524288, 200),
        ):
            self.peer.reply = lambda h, d=data, s=status: h.fixed(d, s)
            with self.assertRaises(RuntimeError):
                self.client.warm_catalog()
        self.assertEqual(self.handshake.call_count, 4)

    def test_chunked_catalog_limit_without_a_declared_size(self):
        def reply(peer):
            data = b'{"data":[]}'
            peer.wfile.write(
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                + b"%x\r\n" % len(data)
                + data
                + b"\r\n"
                + b"80000\r\n"
                + b" " * 524288
                + b"\r\n0\r\n\r\n"
            )

        self.peer.reply = reply
        with self.assertRaises(RuntimeError):
            self.client.warm_catalog()
        self.assertIsNone(self.client._conn.sock)

    def test_tls_failure_never_writes_a_request(self):
        self.handshake.side_effect = ssl.SSLCertVerificationError("private")
        with self.assertRaises(RuntimeError) as failure:
            self.send()
        self.assertNotIn("private", str(failure.exception))
        self.assertEqual(self.peer.calls, [])
        self.handshake.assert_called_once()


if __name__ == "__main__":
    unittest.main()
