"""Only local Unix socket pairs and synthetic claims. No CLI or real accounts."""

import http.client
import json
import socket
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

from gateway import DispatchPaused, Handler
from runtime import Failure
from schema import Request, digest


KEY = "synthetic-only"
BODY = b'{"model":"opus","messages":[{"role":"user","content":"private test text"}]}'
SESSION = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


class UnixHandler(Handler):
    disable_nagle_algorithm = False


@contextmanager
def channel(server):
    client, peer = socket.socketpair()

    def serve():
        with peer:
            UnixHandler(peer, ("127.0.0.1", 0), server)

    with ThreadPoolExecutor(max_workers=1) as executor:
        done = executor.submit(serve)
        with client:
            client.settimeout(2)
            yield client
        done.result(timeout=2)


def packet(*, body=BODY, key=KEY, fields="", length=None, path="/v1/messages"):
    size = len(body) if length is None else length
    return (
        f"POST {path} HTTP/1.1\r\nHost: slot.invalid\r\n"
        f"Content-Length: {size}\r\nx-api-key: {key}\r\n"
        f"X-Orbit-Keepalive: 120\r\nX-Orbit-Relay-Idle: 600\r\n{fields}\r\n"
    ).encode() + body


def receive(sock):
    with http.client.HTTPResponse(sock) as response:
        response.begin()
        return response.status, response.headers, response.read()


class PreclaimTests(unittest.TestCase):
    def setUp(self):
        self.app = SimpleNamespace(
            users={digest(KEY)},
            mode="live",
            base_url=None,
            timeout_tools=60,
            deepseek_key=None,
            passive_quota=None,
            login=Mock(),
            claim=Mock(),
            drop=Mock(),
            save_receipt=Mock(),
            record=Mock(),
        )

    def assert_no_dispatch(self):
        self.app.save_receipt.assert_not_called()
        self.app.drop.assert_not_called()
        self.app.record.assert_not_called()

    def test_paused_slot_is_distinct_from_auth_failure_and_never_bills(self):
        self.app.claim.side_effect = DispatchPaused()
        with channel(self.app) as sock:
            sock.sendall(packet())
            status, headers, raw = receive(sock)
            self.assertEqual(status, 403)
            self.assertEqual(headers.get_all("X-Should-Retry"), ["false"])
            self.assertRegex(headers["X-Request-ID"], r"^pre_[a-f0-9]{32}$")
            self.assertNotIn("X-Session-ID", headers)
            err = json.loads(raw)["error"]
            self.assertEqual(err["type"], "permission_error")
            self.assertEqual(err["code"], "terminal_dispatch_paused")
        self.assert_no_dispatch()

    def test_authenticated_conflicts_reuse_tunnel_but_never_make_receipts(self):
        self.app.claim.side_effect = [
            Failure(409, "No matching pending tool."),
            Failure(410, "Tool handoff expired."),
        ]
        ids = set()
        with channel(self.app) as sock:
            for code, message in [
                (409, "No matching pending tool."),
                (410, "Tool handoff expired."),
            ]:
                sock.sendall(packet(fields="X-Request-ID: private-input\r\n"))
                status, headers, raw = receive(sock)
                self.assertEqual(status, code)
                self.assertEqual(headers.get_all("X-Should-Retry"), ["false"])
                self.assertEqual(headers.get_all("Keep-Alive"), ["timeout=615"])
                self.assertNotIn("Connection", headers)
                self.assertNotIn("X-Session-ID", headers)
                self.assertNotIn("X-Orbit-History", headers)
                self.assertEqual(int(headers["Content-Length"]), len(raw))
                (diagnostic,) = headers.get_all("X-Request-ID")
                self.assertRegex(diagnostic, r"^pre_[a-f0-9]{32}$")
                ids.add(diagnostic)
                self.assertEqual(
                    json.loads(raw),
                    {
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "message": message,
                            "code": str(code),
                        },
                    },
                )
                self.assertNotIn("private", str(headers))
                self.assertNotIn(KEY, str(headers))
            # A subsequent request on the very same tunnel must authenticate
            # again. It cannot inherit the preceding claim's diagnostic ID.
            sock.sendall(packet(key="invalid-owner"))
            status, headers, _ = receive(sock)
            self.assertEqual(status, 401)
            self.assertNotIn("X-Request-ID", headers)
            self.assertNotIn("X-Should-Retry", headers)
            self.assertEqual(headers["Connection"], "close")
        self.assertEqual(len(ids), 2)
        self.assertEqual(self.app.claim.call_count, 2)
        self.assert_no_dispatch()

    def test_short_valid_json_and_early_rejections_force_close(self):
        for case, status in [
            ("short", 400),
            ("duplicate", 400),
            ("login", 409),
            ("invalid_owner", 401),
            ("malformed", 400),
        ]:
            with self.subTest(case=case), channel(self.app) as sock:
                self.app.login.check_ready.side_effect = (
                    Failure(409, "Login busy") if case == "login" else None
                )
                sock.sendall(
                    packet(
                        length=len(BODY) + 1 if case == "short" else None,
                        fields="Content-Length: 0\r\n" if case == "duplicate" else "",
                        key="bad" if case == "invalid_owner" else KEY,
                        body=b"{" if case == "malformed" else BODY,
                    )
                )
                # Only the truncated input needs EOF. An early 401/409 can
                # already have closed the peer by the time sendall returns.
                if case == "short":
                    sock.shutdown(socket.SHUT_WR)
                code, headers, _ = receive(sock)
                self.assertEqual(code, status)
                self.assertEqual(headers["Connection"], "close")
                self.assertNotIn("Keep-Alive", headers)
                self.assertNotIn("X-Request-ID", headers)
        self.app.claim.assert_not_called()
        self.assert_no_dispatch()

    def test_adapters_keep_late_instructions_in_the_turn_before_claiming(self):
        self.app.claim.side_effect = Failure(409, "Session conflict")
        with channel(self.app) as sock:
            for path, key, role in (
                ("/v1/chat/completions", "messages", "developer"),
                ("/v1/responses", "input", "developer"),
                ("/v1/messages", "messages", "system"),
            ):
                with self.subTest(path=path):
                    messages = [
                        {"role": "user", "content": "question"},
                        {"role": role, "content": "late instruction"},
                    ]
                    body = json.dumps({"model": "opus", key: messages}).encode()
                    sock.sendall(packet(path=path, body=body))
                    status, headers, raw = receive(sock)
                    self.assertEqual(status, 409)
                    self.assertRegex(headers["X-Request-ID"], r"^pre_[a-f0-9]{32}$")
                    self.assertNotIn(b"late instruction", raw)
                    req = self.app.claim.call_args.args[1]
                    self.assertEqual(req.path, path)
                    if role == "developer":
                        self.assertFalse(req.system)
                        self.assertEqual(
                            json.dumps(req.messages).count("late instruction"), 1
                        )
                    else:
                        self.assertEqual(req.system, "late instruction")
                        self.assertNotIn("late instruction", json.dumps(req.messages))
        self.assert_no_dispatch()

    def test_explicit_close_and_nonconflicts_do_not_extend_a_lease(self):
        for status in (409, 410, 429, 500, 503):
            with self.subTest(status=status), channel(self.app) as sock:
                self.app.claim.side_effect = Failure(status, "Busy")
                close = status in (409, 410)
                sock.sendall(packet(fields="Connection: close\r\n" if close else ""))
                code, headers, _ = receive(sock)
                self.assertEqual(code, status)
                self.assertEqual(headers["Connection"], "close")
                self.assertNotIn("Keep-Alive", headers)
                self.assertEqual("X-Request-ID" in headers, close)
        self.assert_no_dispatch()

    def test_http_only_interleaved_results_and_a_short_followup_on_one_tunnel(self):
        self.app.mode = "demo"
        self.app.claim.side_effect = Failure(409, "No matching pending tool.")
        parts = [
            {"type": "tool_result", "tool_use_id": "toolu_b", "content": "two"},
            {"type": "text", "text": "next"},
            {"type": "tool_result", "tool_use_id": "toolu_a", "content": "one"},
        ]
        body = {"model": "opus", "messages": [{"role": "user", "content": parts}]}
        with self.assertRaisesRegex(ValueError, "Supply one result"):
            Request(body)
        with channel(self.app) as sock:
            sock.sendall(packet(body=json.dumps(body).encode()))
            code, headers, _ = receive(sock)
            self.assertEqual(code, 409)
            self.assertRegex(headers["X-Request-ID"], r"^pre_[a-f0-9]{32}$")
            req = self.app.claim.call_args.args[1]
            self.assertEqual(list(req.results), ["toolu_b", "toolu_a"])
            self.assertEqual(req.prompt, [parts[1]])
            sock.sendall(packet(length=len(BODY) + 1))
            sock.shutdown(socket.SHUT_WR)
            code, headers, _ = receive(sock)
            self.assertEqual(code, 400)
            self.assertNotIn("X-Request-ID", headers)
            self.assertEqual(headers["Connection"], "close")
            self.assertEqual(sock.recv(1), b"")
        self.app.claim.assert_called_once()
        self.assert_no_dispatch()

    def test_postclaim_errors_keep_real_request_id_and_close_even_mid_stream(self):
        for status, stream in [(409, False), (502, False), (502, True)]:
            with self.subTest(status=status, stream=stream), channel(self.app) as sock:
                slot = Mock(
                    id=SESSION,
                    started=time.monotonic(),
                    timing={},
                    pending={},
                    first_ms=None,
                    reused=False,
                    resuming=False,
                )

                def fail(req, emit):
                    if req.stream:
                        emit({"type": "message_start", "message": {}})
                    raise Failure(status, "Interrupted")

                slot.turn.side_effect = fail
                self.app.claim.return_value = slot
                body = json.dumps({**json.loads(BODY), "stream": stream}).encode()
                sock.sendall(packet(body=body))
                code, headers, raw = receive(sock)
                self.assertEqual(code, 200 if stream else status)
                self.assertEqual(headers["X-Session-ID"], SESSION)
                self.assertRegex(headers["X-Request-ID"], r"^req_[a-f0-9]{32}$")
                if stream:
                    self.assertIn(b"event: error", raw)
                else:
                    self.assertEqual(headers["Connection"], "close")
                self.assertEqual(sock.recv(1), b"")
        self.assertEqual(self.app.record.call_count, 3)
        self.assertEqual(self.app.drop.call_count, 3)
