"""Exercise the private worker over loopback. No VM, gateway, database or real credentials."""

import http.client
import io
import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import fleet
import guest_http

import worker

ROOT = "/control/slots"
UPSTREAM = "fixture-only-upstream-value"
SESSION = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
MANAGEMENT = ROOT + "/slot/management"
EMPTY_NOTES = {"revision": 0, "supplier": None, "subscription_expires_at": None}
NOTES = {
    "revision": 0,
    "supplier": "测试 供应商",
    "subscription_expires_at": "2028-02-29",
}


@contextmanager
def serving(server):
    with server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(2)


class Guest(BaseHTTPRequestHandler):
    """Capture only test requests on an ephemeral localhost socket."""

    def log_message(self, *_):
        pass

    def respond(self):
        body = self.rfile.read(int(self.headers.get("content-length", "0")))
        self.server.calls.append((self.command, self.path, self.headers, body))
        status, raw = 200, b"{}"
        if self.path == "/v1/dispatch":
            enabled = self.command == "GET"
            raw = json.dumps({"enabled": enabled, "revision": 123 if enabled else 124}).encode()
            status, raw = getattr(self.server, "dispatch", (200, raw))
        if self.path == "/v1/subscription":
            status, raw = self.server.subscription
        if self.path == "/v1/capacity":
            status, raw = self.server.capacity
        if self.path in worker.INFERENCE_PATHS:
            status = getattr(self.server, "inference_status", status)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Session-ID", getattr(self.server, "session", SESSION))
        for value in getattr(self.server, "turn_limits", ()):
            self.send_header("X-Orbit-Turn-Limit", value)
        if self.path == "/v1/subscription":
            self.send_header("X-Request-ID", "fixture-private")
        if self.headers.get("X-Conversation-ID"):
            self.send_header("X-Conversation-ID", self.headers["X-Conversation-ID"])
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_DELETE = respond


class WorkerTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = root / "console"
        self.enterContext(patch.object(fleet.vm, "STATE", root))
        self.guest = self.enterContext(
            serving(ThreadingHTTPServer(("127.0.0.1", 0), Guest))
        )
        self.guest.calls = []
        self.starts = []

        def start(machine, upstream=None):
            self.starts.append((machine.spec["id"], upstream))
            machine.port = self.guest.server_port
            machine.process = SimpleNamespace(poll=lambda: None)
            machine.state = "ready"
            machine.since = len(self.starts)

        self.enterContext(patch.object(fleet.Machine, "start", start))
        self.runtime = self.enterContext(ExitStack())
        self.restart()

    def restart(self):
        self.runtime.close()
        self.registry = fleet.Fleet(self.directory)
        self.server = self.runtime.enter_context(serving(worker.Server(self.registry)))

    def request(
        self, method, path=ROOT, body=None, *, admin=True, headers=(), host=None
    ):
        if isinstance(body, bytes):
            data = body
        else:
            data = b"" if body is None else json.dumps(body).encode()
        with closing(
            http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        ) as conn:
            conn.putrequest(method, path, skip_host=True)
            conn.putheader("Host", host or self.server.permit)
            if admin:
                conn.putheader("X-Slot-Admin", self.server.token)
            for name, value in headers:
                conn.putheader(name, value)
            conn.putheader("Content-Length", str(len(data)))
            conn.endheaders(data)
            with conn.getresponse() as res:
                self.reply_limits = res.headers.get_all("X-Orbit-Turn-Limit", [])
                self.assertIsNone(res.getheader("X-Orbit-Admission"))
                self.assertEqual(res.getheader("Cache-Control"), "no-store")
                self.assertIsNone(res.getheader("X-Conversation-ID"))
                self.assertIsNone(res.getheader("X-Claude-Code-Session-ID"))
                if any(route in path for route in worker.ADMIN_PATHS):
                    self.assertIsNone(res.getheader("X-Session-ID"))
                    self.assertIsNone(res.getheader("X-Request-ID"))
                else:
                    self.assertIn(res.getheader("X-Session-ID"), (None, SESSION))
                raw = res.read()
                self.assertFalse(self.server.token.encode() in raw)
                self.assertFalse(UPSTREAM.encode() in raw)
                return res.status, json.loads(raw)

    def expect(self, code, *args, **kwargs):
        status, value = self.request(*args, **kwargs)
        self.assertEqual(status, code)
        return value

    def reserve(self, name="first", mode="demo", **extra):
        body = dict(name=name, mode=mode, **extra)
        row = self.expect(202, "POST", ROOT, body)
        self.assertRegex(row["reservation_id"], r"^[A-Za-z0-9_-]{43}$")
        self.assertNotIn("key", row)
        return row

    def finish(self, row, action="commit", code=202, **extra):
        return self.expect(
            code,
            "POST",
            f"{ROOT}/{row['id']}/{action}",
            {"reservation_id": row["reservation_id"], **extra},
        )

    def listing(self):
        return self.expect(200, "GET")["data"]

    def test_ready_inventory_is_a_private_projection_without_management_io(self):
        path = ROOT + "?view=ready"
        self.assertEqual(self.expect(200, "GET", path), {"data": []})
        self.registry.add(
            "native",
            "native",
            proxy_id="px-1",
            proxy_url="socks5h://example.invalid:1080",
            proxy_expect="192.0.2.7",
        )
        self.registry.add("direct", "demo")
        self.registry.add("offline", "native", start=False)
        self.registry.add("boot", "demo", start=False).state = "starting"
        self.reserve("pending")
        saved = self.expect(200, "POST", MANAGEMENT, NOTES)
        full = self.listing()
        self.assertEqual(len(full), 4)
        self.assertEqual(full[0]["management"], saved)
        with (
            patch.object(self.registry, "admin_slots") as admin,
            patch.object(fleet, "_management_lock") as lock,
            patch.object(fleet, "_read_management") as read,
        ):
            inventory = self.expect(200, "GET", path)
            admin.assert_not_called()
            lock.assert_not_called()
            read.assert_not_called()
        self.assertEqual(
            inventory,
            {
                "data": [
                    {"id": "slot", "state": "ready", "proxy_id": "px-1", "since": 1},
                    {"id": "slot2", "state": "ready", "proxy_id": None, "since": 2},
                ]
            },
        )
        self.assertEqual(self.listing(), full)
        self.assertEqual(self.expect(200, "GET", ROOT + "?view=other")["data"], full)
        self.assertEqual(self.guest.calls, [])

    def test_management_is_native_admin_only_and_works_offline(self):
        machine = self.registry.add("one", "native", start=False)
        self.registry.add("two", "demo", start=False)
        self.registry.add("three", "deepseek", UPSTREAM, start=False)
        registry = self.registry.file.read_bytes()
        self.assertEqual(self.listing()[0]["management"], EMPTY_NOTES)
        for row in self.listing()[1:]:
            self.assertNotIn("management", row)
            self.expect(400, "POST", f"{ROOT}/{row['id']}/management", NOTES)
        self.expect(401, "POST", MANAGEMENT, NOTES, admin=False)
        self.expect(404, "GET", MANAGEMENT)
        self.expect(404, "POST", ROOT + "/slot4/management", NOTES)
        self.assertFalse(machine.management_file.exists())
        saved = self.expect(200, "POST", MANAGEMENT, NOTES)
        self.assertEqual(saved, dict(NOTES, revision=1))
        self.assertEqual(self.registry.file.read_bytes(), registry)
        self.assertEqual(stat.S_IMODE(machine.management_file.stat().st_mode), 0o600)
        self.assertEqual(json.loads(machine.management_file.read_text()), saved)
        self.assertFalse(machine.snapshot.exists())
        self.assertEqual(self.starts, [])
        self.assertEqual(self.guest.calls, [])
        self.restart()
        self.assertEqual(self.listing()[0]["management"], saved)
        self.expect(401, "GET", ROOT, admin=False)
        self.expect(409, "POST", MANAGEMENT, EMPTY_NOTES)
        self.expect(404, "POST", ROOT + "/slot/v1/management", NOTES)
        for row in (
            self.registry.public()[0],
            self.expect(200, "GET", ROOT + "/slot/v1/runtime"),
            self.expect(202, "POST", ROOT + "/slot/start"),
            self.expect(200, "GET", ROOT + "/slot/v1/slots"),
        ):
            self.assertNotIn("management", row)
            self.assertNotIn(NOTES["supplier"], json.dumps(row, ensure_ascii=False))
        self.assertEqual(len(self.guest.calls), 1)
        self.assertEqual(self.guest.calls[0][3], b"")
        cleared = self.expect(200, "POST", MANAGEMENT, dict(EMPTY_NOTES, revision=1))
        self.assertEqual(cleared, dict(EMPTY_NOTES, revision=2))

    def test_management_requires_exact_body_and_no_selectors(self):
        machine = self.registry.add("one", "native", start=False)
        for selector in (
            "X-Session-ID",
            "X-Conversation-ID",
            "X-Claude-Code-Session-ID",
        ):
            self.expect(400, "POST", MANAGEMENT, NOTES, headers=[(selector, SESSION)])
        for suffix in ("?", "?slot=slot2"):
            self.expect(400, "POST", MANAGEMENT + suffix, NOTES)
        for bad in (
            b"",
            b"\xff",
            b"[]",
            b"null",
            b"{}",
            b'{"revision":0,"revision":0,"supplier":null,"subscription_expires_at":null}',
            {"revision": 0, "supplier": None},
            dict(NOTES, slot="slot2"),
        ):
            with self.subTest(body=bad):
                self.expect(400, "POST", MANAGEMENT, bad)
        invalid = {
            "revision": (None, False, 1.0, -1, 2**53, "1"),
            "supplier": (
                "",
                False,
                {},
                " 前",
                "后 ",
                "a\nb",
                "\u200b",
                "\ud800",
                "汉" * 65,
            ),
            "subscription_expires_at": (
                "",
                1,
                [],
                "20260201",
                "2026-2-01",
                "2026-02-29",
                "2025-04-31",
                "1999-12-31",
                "2100-01-01",
                "2025-01-01T00:00:00Z",
                "２０２５-01-01",
            ),
        }
        for field, values in invalid.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    self.expect(400, "POST", MANAGEMENT, NOTES | {field: value})
        padded = json.dumps(NOTES).encode().ljust(4096)
        self.expect(413, "POST", MANAGEMENT, padded + b" ")
        self.assertFalse(machine.management_file.exists())
        self.expect(200, "POST", MANAGEMENT, padded)
        for revision, date in enumerate(("2000-01-01", "2099-12-31"), 1):
            value = dict(
                NOTES,
                revision=revision,
                supplier="😀" * 64,
                subscription_expires_at=date,
            )
            result = self.expect(200, "POST", MANAGEMENT, value)
            self.assertEqual(result, dict(value, revision=revision + 1))
        self.assertEqual(self.guest.calls, [])

    def test_management_cas_survives_concurrent_worker_generations(self):
        self.registry.add("one", "native", start=False)
        workers = [fleet.Fleet(self.directory) for _ in range(8)]
        barrier = threading.Barrier(len(workers))

        def save(item):
            number, registry = item
            machine = registry.select("slot")
            barrier.wait(3)
            try:
                return registry.set_management(
                    machine, dict(NOTES, supplier=str(number))
                )
            except fleet.Invalid as exc:
                self.assertEqual(exc.code, 409)
                return None

        with ThreadPoolExecutor(max_workers=len(workers)) as pool:
            results = list(pool.map(save, enumerate(workers)))
        (winner,) = [record for record in results if record]
        self.assertEqual(winner["revision"], 1)
        self.restart()
        self.assertEqual(self.listing()[0]["management"], winner)

    def test_management_sidecar_is_bound_to_both_key_and_id(self):
        machine = self.registry.add("one", "native", start=False)
        self.expect(200, "POST", MANAGEMENT, NOTES)
        for spec in (
            dict(machine.spec, key="slot-" + "B" * 43),
            dict(machine.spec, id="slot2"),
            machine.spec,
        ):
            # Simulate restoring a different private registry in this fixture.
            fleet.write_private(self.registry.file, json.dumps([spec]))
            self.restart()
            expected = dict(NOTES, revision=1) if spec == machine.spec else EMPTY_NOTES
            self.assertEqual(self.listing()[0]["management"], expected)

    def test_management_corruption_is_local_and_never_overwritten(self):
        one = self.registry.add("one", "native", start=False)
        two = self.registry.add("two", "native", start=False)
        path = one.management_file
        saved = self.expect(200, "POST", ROOT + "/slot2/management", NOTES)

        def unavailable():
            first, second = self.listing()
            self.assertIsNone(first["management"])
            self.assertEqual(second["management"], saved)
            self.expect(503, "POST", MANAGEMENT, NOTES)

        path.symlink_to(two.management_file)
        unavailable()
        self.assertTrue(path.is_symlink())
        for raw in ("{", " " * 4097, json.dumps(dict(NOTES, revision=1, extra=0))):
            fleet.write_private(path, raw)
            unavailable()
            self.assertEqual(path.read_text(), raw)
        fleet.write_private(path, json.dumps(saved))
        path.chmod(0o644)
        unavailable()
        path.chmod(0o600)
        original = set(self.directory.iterdir())
        with patch.object(os, "replace", side_effect=OSError("fixture write failed")):
            self.expect(503, "POST", MANAGEMENT, dict(EMPTY_NOTES, revision=1))
        self.assertEqual(set(self.directory.iterdir()), original)
        self.assertEqual(self.listing()[0]["management"], saved)

    def test_reserve_abort_reuse_and_commit_are_separate(self):
        first = self.reserve()
        self.assertEqual(first["id"], "slot")
        self.assertFalse(self.registry.file.exists())
        self.assertEqual(self.listing(), [])
        self.expect(404, "GET", ROOT + "/slot/v1/runtime")
        self.expect(404, "POST", ROOT + "/slot/start", {})
        self.assertEqual(self.starts, [])
        self.finish(first, "abort")
        self.finish(first, "commit", 409)
        self.assertFalse(self.registry.file.exists())
        second = self.reserve("second")
        self.assertEqual(second["id"], first["id"])
        self.assertFalse(first["reservation_id"] == second["reservation_id"])
        for action in ("abort", "commit"):
            self.finish(first, action, 409)
        self.assertEqual(self.starts, [])
        ready = self.finish(second)
        self.assertEqual(ready["name"], "second")
        self.assertNotIn("reservation_id", ready)
        self.assertEqual(self.listing(), [ready])
        self.assertEqual(self.starts, [("slot", None)])
        self.finish(second, "commit", 409)
        self.finish(second, "abort", 409)
        self.assertEqual(self.starts, [("slot", None)])

    def test_lost_commit_response_can_be_recovered_without_a_second_vm(self):
        row = self.reserve("one")
        initial = self.finish(row)
        self.assertEqual(initial, self.finish(row, retry=True))
        self.finish(row, "commit", 409, retry=True, reservation_id="stale")
        self.finish(row, "abort", 409, retry=True)
        self.assertEqual(self.starts, [("slot", None)])
        with patch.object(fleet, "time", SimpleNamespace(monotonic=lambda: last)):
            last = self.registry.committed["slot"][1] + 1
            self.finish(row, "commit", 409, retry=True)
        self.assertNotIn(row["reservation_id"], self.registry.file.read_text())

    def test_malformed_expired_or_cross_slot_reservations_are_rejected(self):
        a = self.reserve()
        b = self.reserve("second")
        for action in ("commit", "abort"):
            path = f"{ROOT}/{a['id']}/{action}"
            self.expect(400, "POST", path, [])
            self.expect(409, "POST", path, {})
            self.finish(a, action, 409, reservation_id="incorrect")
            self.finish(a, action, 409, reservation_id=b["reservation_id"])
        self.assertFalse(self.registry.file.exists())
        self.assertEqual(self.starts, [])
        later = time.monotonic() + 121
        with patch.object(fleet, "time", SimpleNamespace(monotonic=lambda: later)):
            self.finish(a, "commit", 409)
            self.finish(b, "abort", 409)
            fresh = self.reserve()
            self.assertEqual(fresh["id"], a["id"])
            self.finish(a, "abort", 409)
            self.finish(fresh)
        self.assertEqual(self.starts, [("slot", None)])

    def test_concurrent_reserve_and_commit_have_one_winner(self):
        def race(operation):
            barrier = threading.Barrier(8, timeout=5)

            def run(_):
                barrier.wait()
                return operation()

            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(run, range(8)))
            self.assertEqual(sorted(code for code, _ in results), [202] + [409] * 7)
            return next(row for code, row in results if code == 202)

        row = race(
            lambda: self.request("POST", ROOT, {"name": "shared", "mode": "demo"})
        )
        self.assertEqual(self.starts, [])
        race(
            lambda: self.request(
                "POST",
                f"{ROOT}/{row['id']}/commit",
                {"reservation_id": row["reservation_id"]},
            )
        )
        self.assertEqual(self.starts, [("slot", None)])
        self.assertEqual(len(self.listing()), 1)
        self.assertEqual(len(json.loads(self.registry.file.read_text())), 1)

    def test_failed_inventory_write_does_not_publish_or_launch_the_new_slot(self):
        first = self.finish(self.reserve())
        before = self.registry.file.read_bytes()
        second = self.reserve("second")
        with patch.object(fleet, "write_private", side_effect=OSError("fixture error")):
            self.finish(second, code=502)
        self.assertTrue(self.registry.file.read_bytes() == before)
        self.assertEqual(self.listing(), [first])
        self.assertEqual(self.starts, [("slot", None)])
        self.finish(second)
        self.assertEqual(self.starts, [("slot", None), ("slot2", None)])
        self.assertEqual([row["id"] for row in self.listing()], ["slot", "slot2"])

    def test_skips_db_ids_reserved_by_previous_interrupted_creation(self):
        first = self.reserve()
        self.finish(first, "abort")
        row = self.reserve("retry", first=2)
        self.assertEqual(row["id"], "slot2")
        self.finish(row)
        for value in (0, True, 10000, "2"):
            self.expect(
                400, "POST", ROOT, {"mode": "native", "name": "bad", "first": value}
            )

    def test_issued_slot_skips_existing_disks_and_ignores_identity_overrides(self):
        disks = self.directory.parent / "vm"
        (disks / "slot").mkdir(parents=True)
        (disks / "slot2").symlink_to(disks / "missing")
        supplied_key = "slot-" + "A" * 43
        row = self.reserve(id="slot", key=supplied_key)
        self.assertEqual(row["id"], "slot3")
        ready = self.finish(
            row, id="slot", name="other", mode="native", key=supplied_key
        )
        self.assertEqual(
            (ready["id"], ready["name"], ready["mode"]), ("slot3", "first", "demo")
        )
        self.assertFalse(self.registry.select("slot3").spec["key"] == supplied_key)
        self.assertEqual(self.starts, [("slot3", None)])

    def test_restart_only_restores_committed_inventory_and_private_guest_keys(self):
        row = self.reserve("private", "deepseek", upstream_key=UPSTREAM)
        self.finish(row, code=400)
        self.assertFalse(self.registry.file.exists())
        committed = self.finish(row, upstream_key=UPSTREAM)
        self.assertTrue(self.starts == [("slot", UPSTREAM)])
        pending = self.reserve("not committed")
        previous = self.server.token
        local = self.registry.select("slot").spec["key"]
        self.assertTrue(fleet.LOCAL_KEY.fullmatch(local))
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.registry.file.stat().st_mode), 0o600)
        for file in self.directory.rglob("*"):
            if file.is_file():
                raw = file.read_bytes()
                for secret in (
                    previous,
                    UPSTREAM,
                    row["reservation_id"],
                    pending["reservation_id"],
                ):
                    self.assertFalse(secret.encode() in raw)
        self.assertEqual(
            set(json.loads(self.registry.file.read_text())[0]),
            {"id", "key", "name", "mode"},
        )
        self.assertFalse(local in json.dumps([committed, self.listing()]))
        self.restart()
        self.expect(401, "GET", admin=False, headers=[("X-Slot-Admin", previous)])
        self.finish(pending, code=409)
        self.assertEqual(len(self.starts), 1)
        (restored,) = self.listing()
        self.assertEqual(
            (restored["id"], restored["name"], restored["mode"], restored["state"]),
            ("slot", "private", "deepseek", "stopped"),
        )
        self.assertTrue(self.registry.select("slot").spec["key"] == local)
        self.assertFalse(local in json.dumps(restored))
        self.expect(202, "POST", ROOT + "/slot/start", {"upstream_key": UPSTREAM})
        self.assertEqual(len(self.starts), 2)

    def test_registry_rejects_corrupt_ids_duplicate_credentials_and_public_permissions(
        self,
    ):
        self.finish(self.reserve())
        original = json.loads(self.registry.file.read_text())[0]
        for rows in (
            [dict(original, id="../slot")],
            [dict(original, mode="unknown")],
            [dict(original, key="invalid")],
            [original, original],
            [original, dict(original, id="slot2", name="other")],
        ):
            self.registry.file.write_text(json.dumps(rows))
            with self.assertRaises(fleet.Invalid):
                fleet.Fleet(self.directory)
        self.registry.file.write_text(json.dumps([original]))
        self.registry.file.chmod(0o644)
        with self.assertRaises(fleet.Invalid):
            fleet.Fleet(self.directory)

    def test_bad_host_origin_or_admin_cannot_read_or_reserve(self):
        same = "http://" + self.server.permit
        self.expect(200, "GET", headers=[("Origin", same)])
        for code, options in (
            (403, {"host": "other.invalid"}),
            (403, {"headers": [("Host", self.server.permit)]}),
            (403, {"headers": [("Origin", "http://other.invalid")]}),
            (403, {"headers": [("Origin", same), ("Origin", same)]}),
            (401, {"admin": False}),
            (401, {"admin": False, "headers": [("X-Slot-Admin", "wrong")]}),
            (401, {"headers": [("X-Slot-Admin", self.server.token)]}),
        ):
            self.expect(code, "GET", **options)
            self.expect(code, "GET", ROOT + "?view=ready", **options)
            self.expect(
                code, "POST", ROOT, {"name": "invalid", "mode": "demo"}, **options
            )
        self.assertFalse(self.registry.pending)
        self.assertFalse(self.registry.file.exists())

    def test_public_routes_are_never_worker_routes(self):
        self.finish(self.reserve())
        guest_key = self.registry.select("slot").spec["key"]
        headers = [("X-Api-Key", guest_key), ("Authorization", "Bearer " + guest_key)]
        for method, path in (
            ("GET", "/v1/models"),
            ("GET", "/v1/slots"),
            ("POST", "/v1/messages"),
            ("POST", "/v1/chat/completions"),
            ("POST", "/v1/responses"),
            ("GET", "/api/panel/terminal-slots"),
        ):
            self.expect(401, method, path, admin=False, headers=headers)
            self.expect(404, method, path)
        self.expect(401, "GET", ROOT + "/slot/v1/models", admin=False, headers=headers)
        self.expect(
            401, "POST", ROOT + "/slot/v1/messages", {}, admin=False, headers=headers
        )
        self.assertEqual(self.guest.calls, [])

    def test_runtime_distinguishes_provider_references_from_inline_media(self):
        for mode in ("native", "demo", "deepseek"):
            options = {"upstream_key": UPSTREAM} if mode == "deepseek" else {}
            row = self.reserve(mode, mode=mode, **options)
            self.finish(row, **options)
            info = self.expect(200, "GET", f"{ROOT}/{row['id']}/v1/runtime")
            caps = info["capabilities"]
            self.assertEqual(caps["inline_only"], mode != "native")
            self.assertEqual(caps["claude_file_id"], mode == "native")
            self.assertEqual(caps["https_pdf_reference"], mode == "native")
            self.assertEqual(caps["tool_result_media"], [] if mode == "deepseek" else ["inline_image"])
            self.assertTrue(caps["legacy_chat_functions"])
            self.assertNotIn("responses_websocket", caps)

    def test_slot_paths_route_get_and_post_to_the_right_guest(self):
        for name in ("first", "second"):
            self.finish(self.reserve(name))
        for bad in ("slot0", "slot01", "slot3", "slot10000", "SLOT", "..", "slot%32"):
            self.expect(404, "GET", f"{ROOT}/{bad}/v1/runtime")
            self.expect(404, "POST", f"{ROOT}/{bad}/v1/messages", {})
        self.assertEqual(self.guest.calls, [])
        for slot in ("slot", "slot2"):
            prefix = f"{ROOT}/{slot}/v1"
            runtime = self.expect(200, "GET", prefix + "/runtime")
            self.assertEqual(runtime["id"], slot)
            features = runtime["capabilities"]
            self.assertEqual(features["max_request_bytes"], 32 * 1024 * 1024)
            self.assertEqual(features["max_generation_options_bytes"], 96 * 1024)
            self.assertEqual(features["max_options_with_tools_bytes"], 2 * 1024 * 1024)
            self.assertEqual(features["max_tools"], 256)
            self.assertEqual(features["token_counts"], "local_estimate")
            self.assertEqual("pdf" in features["input"], runtime["mode"] != "deepseek")
            self.assertIn("/v1/responses", features["protocols"])
            self.expect(200, "GET", prefix + "/usage?limit=3")
            self.expect(
                200,
                "POST",
                prefix + "/messages",
                {"model": "sonnet"},
                headers=[
                    ("X-Session-ID", SESSION),
                    ("X-Api-Key", "ignored"),
                    ("Cookie", "unused"),
                ],
            )
            get, post = self.guest.calls[-2:]
            self.assertEqual(get[:2], ("GET", "/v1/usage?limit=3"))
            self.assertEqual(post[:2], ("POST", "/v1/messages"))
            self.assertEqual(post[2]["X-Session-ID"], SESSION)
            self.assertEqual(json.loads(post[3]), {"model": "sonnet"})
            for _, _, headers, _ in (get, post):
                self.assertTrue(
                    headers["x-api-key"] == self.registry.select(slot).spec["key"]
                )
                self.assertNotIn("X-Slot-Admin", headers)
                self.assertNotIn("Cookie", headers)
        self.assertEqual(len(self.guest.calls), 4)

    def test_only_managed_responses_request_the_compact_format(self):
        self.finish(self.reserve(mode="native"))
        for path in ("responses", "messages", "chat/completions"):
            body = {"model": "sonnet", "tools": []}
            self.expect(
                200, "POST", f"{ROOT}/slot/v1/{path}", body,
                headers=[("X-Orbit-Responses", "client-value")],
            )
            method, forwarded, headers, data = self.guest.calls[-1]
            self.assertEqual((method, forwarded), ("POST", f"/v1/{path}"))
            self.assertEqual(
                headers.get_all("X-Orbit-Responses", []),
                ["vm2api"] if path == "responses" else [],
            )
            self.assertEqual(json.loads(data), body)

    def test_capacity_is_private_native_get_only_and_accepts_no_selector(self):
        self.finish(self.reserve(mode="native"))
        self.finish(self.reserve("second", mode="demo"))
        path = ROOT + "/slot/v1/capacity"
        self.expect(401, "GET", path, admin=False)
        self.expect(404, "GET", ROOT + "/slot2/v1/capacity")
        self.expect(404, "POST", path, {})
        self.expect(400, "GET", path + "?refresh=true")
        self.expect(413, "GET", path, b"x")
        for header in (
            "X-Session-ID",
            "X-Conversation-ID",
            "X-Claude-Code-Session-ID",
            "X-VM2API-Pool",
        ):
            self.expect(400, "GET", path, headers=[(header, SESSION)])
        self.assertFalse(self.guest.calls)
        sample = {
            "status": "ok",
            "checked_at_ms": 12345,
            "stale": False,
            "five_hour": {"used_percentage": 24.5, "resets_at": 1800000000},
            "seven_day": None,
            "seven_day_opus": None,
            "seven_day_sonnet": None,
        }
        record = {
            "plan": {
                "status": "ok",
                "subscription_type": "max",
                "rate_limit_tier": "default_claude_max_5x",
            },
            "quota": sample,
            "max_turns": 6,
        }
        self.guest.turn_limits = ["9"]
        self.guest.capacity = 200, json.dumps(record).encode()
        self.assertEqual(
            self.expect(200, "GET", path, headers=[("X-Orbit-Admission", "ignore")]),
            record,
        )
        self.assertEqual(self.reply_limits, [])
        self.assertEqual(len(self.guest.calls), 1)
        self.assertNotIn("X-Orbit-Admission", self.guest.calls[0][2])
        for changes in (
            {"max_turns": True},
            {"max_turns": 0},
            {"max_turns": 13},
            {"max_turns": "12"},
            {"plan": {"status": "unknown"}},
            {"private": "fixture-only"},
            {"plan": record["plan"] | {"private": "fixture-only"}},
            {"quota": sample | {"private": "fixture-only"}},
            {
                "quota": sample
                | {"five_hour": {"used_percentage": 101, "resets_at": None}}
            },
            {"quota": sample | {"status": "limited"}},
            {"quota": sample | {"checked_at_ms": None}},
        ):
            self.guest.capacity = 200, json.dumps(record | changes).encode()
            self.assertNotIn("fixture-only", str(self.expect(502, "GET", path)))
        for status, raw in (
            (404, b"legacy-private"),
            (200, b"x" * 4097),
            (200, b'{"max_turns":1,"max_turns":2}'),
        ):
            self.guest.capacity = status, raw
            result = self.expect(404 if status == 404 else 502, "GET", path)
            self.assertNotIn("legacy-private", str(result))

    def test_admission_only_flows_between_authenticated_inference_endpoints(self):
        self.finish(self.reserve(mode="native"))
        prefix = ROOT + "/slot/v1/"
        path = prefix + "messages"
        name = "X-Orbit-Admission"
        for bad in ("", "a b", "\t", "é", "x" * 3073):
            self.expect(400, "POST", path, {}, headers=[(name, bad)])
        self.expect(400, "POST", path, {}, headers=[(name, "ok")] * 2)
        self.expect(401, "POST", path, {}, headers=[(name, "ok")], admin=False)
        self.assertFalse(self.guest.calls)
        self.guest.turn_limits = ["12"]
        for method, route in (("GET", "usage"), ("POST", "sessions")):
            self.expect(200, method, prefix + route, headers=[(name, "unused")])
            self.assertNotIn(name, self.guest.calls[-1][2])
            self.assertFalse(self.reply_limits)
        self.expect(200, "POST", path, {})
        self.assertNotIn(name, self.guest.calls[-1][2])
        self.assertFalse(self.reply_limits)
        for route in ("messages", "responses", "chat/completions"):
            policy = "A" * 3072
            self.expect(
                200,
                "POST",
                prefix + route,
                {},
                headers=[(name, policy), ("X-Orbit-Turn-Limit", "1")],
            )
            self.assertEqual(self.guest.calls[-1][2][name], policy)
            self.assertNotIn("X-Orbit-Turn-Limit", self.guest.calls[-1][2])
            self.assertEqual(self.reply_limits, ["12"])
        for limits in (["0"], ["01"], ["13"], ["3", "4"], ["1 "], ["plan"], []):
            self.guest.turn_limits = limits
            self.expect(200, "POST", path, {}, headers=[(name, "test")])
            self.assertFalse(self.reply_limits)
        self.guest.inference_status = 409
        self.guest.turn_limits = ["6"]
        self.expect(409, "POST", path, {}, headers=[(name, "valid")])
        self.assertFalse(self.reply_limits)

    def test_subscription_reads_only_the_selected_guest_and_strips_headers(self):
        self.finish(self.reserve(mode="native"))
        self.finish(self.reserve("second", mode="native"))
        plans = [
            {"status": "ok", "subscription_type": plan}
            for plan in ("free", "pro", "max", "team", "enterprise")
        ]
        for tier in ("default_claude_max_5x", "default_claude_max_20x"):
            plans.append(dict(plans[2], rate_limit_tier=tier, seat_tier=None))
        for seat in ("standard", "premium"):
            plans.append(dict(plans[3], seat_tier=seat, rate_limit_tier=None))
        for status in ("unknown", "signed_out", "busy", "unavailable", "unsupported"):
            plans.append({"status": status, "subscription_type": None})
        for index, plan in enumerate(plans):
            slot = ("slot", "slot2")[index % 2]
            self.guest.subscription = (200, json.dumps(plan).encode())
            result = self.expect(
                200,
                "GET",
                f"{ROOT}/{slot}/v1/subscription",
                headers=[
                    ("Cookie", "unused"),
                    ("Authorization", "Bearer ignored"),
                    ("X-API-Key", "ignored"),
                    ("Sec-Fetch-Site", "same-origin"),
                ],
            )
            self.assertEqual(result, plan)
            method, path, headers, body = self.guest.calls[-1]
            self.assertEqual((method, path, body), ("GET", "/v1/subscription", b""))
            self.assertEqual(
                headers.get_all("x-api-key"), [self.registry.select(slot).spec["key"]]
            )
            for name in ("Cookie", "Authorization", "X-Slot-Admin", "X-Session-ID"):
                self.assertNotIn(name, headers)
        self.assertEqual(len(self.guest.calls), len(plans))

    def test_subscription_rejects_untrusted_requests_without_a_guest_call(self):
        self.finish(self.reserve(mode="native"))
        route = ROOT + "/slot/v1/subscription"
        self.expect(401, "GET", route, admin=False)
        for method in ("POST", "DELETE"):
            self.expect(404, method, route)
        self.expect(404, "GET", route + "/")
        self.expect(404, "GET", ROOT + "/slot/subscription")
        self.expect(404, "GET", "/v1/subscription")
        for suffix in ("?", "?beta=true", "?slot=slot2", "?refresh=true"):
            self.expect(400, "GET", route + suffix)
        for header in (
            "X-Session-ID",
            "X-Conversation-ID",
            "X-Claude-Code-Session-ID",
            "X-VM2API-Pool",
        ):
            self.expect(400, "GET", route, headers=[(header, SESSION)])
        for header in (
            ("Origin", "https://other.test"),
            ("Sec-Fetch-Site", "cross-site"),
        ):
            self.expect(403, "GET", route, headers=[header])
        self.expect(413, "GET", route, {})
        for header in (("Transfer-Encoding", "chunked"), ("Content-Length", "0")):
            self.expect(400, "GET", route, headers=[header])
        self.assertEqual(self.guest.calls, [])

    def test_subscription_rejects_private_or_inconsistent_errors_without_retries(self):
        self.finish(self.reserve(mode="native"))
        route = ROOT + "/slot/v1/subscription"
        private = json.dumps({"status": "unknown", "email": UPSTREAM}).encode()
        cases = [
            (404, private, 404),
            (503, private, 503),
            (302, private, 502),
            (201, private, 502),
            (200, private, 502),
        ]
        for raw in (
            b"null",
            b"{}",
            b'{"status":"ok"}',
            b'{"status":"other"}',
            b'{"status":"ok","subscription_type":"other"}',
            b'{"status":"unknown","subscription_type":"pro"}',
            b'{"status":"busy","rate_limit_tier":"default_claude_max_5x"}',
            b'{"status":"ok","subscription_type":"free","seat_tier":"standard"}',
            b'{"status":"ok","subscription_type":"team","seat_tier":"other"}',
            b'{"status":"ok","subscription_type":"max","rate_limit_tier":42}',
            b'{"status":"ok","subscription_type":"pro","rate_limit_tier":"default_claude_max_20x"}',
            b'{"status":"unknown","status":"unknown"}',
            b'{"status":"busy","seat_tier":null,"seat_tier":null}',
            b'{"status":"busy"}' + b" " * worker.SNAPSHOT_LIMIT,
            b'{"status":"busy"}{}',
            b'{"status":"\xff"}',
        ):
            cases.append((200, raw, 502))
        for status, raw, expected in cases:
            self.guest.subscription = (status, raw)
            self.expect(expected, "GET", route)
        self.assertEqual(len(self.guest.calls), len(cases))

    def test_subscription_requires_a_complete_bounded_response(self):
        self.finish(self.reserve(mode="native"))
        route = ROOT + "/slot/v1/subscription"
        raw = b'{"status":"unknown"}'

        def truncated(handler):
            handler.send_response(200)
            handler.send_header("Content-Length", str(len(raw) + 1))
            handler.end_headers()
            handler.wfile.write(raw)

        def chunked(handler):
            handler.send_response(200)
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            for part in (raw[:5], raw[5:], padding):
                handler.wfile.write(b"%x\r\n" % len(part) + part + b"\r\n")
            handler.wfile.write(b"0\r\n\r\n")

        with patch.object(Guest, "do_GET", truncated):
            self.expect(502, "GET", route)
        with patch.object(Guest, "do_GET", chunked):
            padding = b" " * (worker.SNAPSHOT_LIMIT - len(raw))
            self.assertEqual(self.expect(200, "GET", route), {"status": "unknown"})
            padding += b" "
            self.expect(502, "GET", route)

    def test_cached_quota_releases_read_lease_before_scheduled_refresh(self):
        m = self.registry.add("native", "native")
        route = ROOT + "/slot/v1/quota"
        original = m.connection
        arrived, release = threading.Event(), threading.Event()

        @contextmanager
        def delayed(*, http=False):
            with original(http=http) as pool:
                yield pool
                arrived.set()
                if not release.wait(2):
                    raise AssertionError("read lease hung")

        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                with patch.object(m, "connection", delayed):
                    pending = executor.submit(self.request, "GET", route)
                    self.assertTrue(arrived.wait(1))
                    with self.assertRaises(TimeoutError):
                        pending.result(timeout=0.05)
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=2)[0], 200)
        self.assertEqual(m.active, 0)
        self.expect(
            200,
            "POST",
            route,
            {"refresh": True, "if_since": m.since, "if_proxy_id": None},
        )
        self.assertEqual([call[0] for call in self.guest.calls], ["GET", "POST"])

    def test_scheduled_quota_requires_the_same_idle_generation_and_native_mode(self):
        m = self.registry.add(
            "native",
            "native",
            proxy_id="fixture-proxy",
            proxy_url="socks5h://example.invalid:1080",
            proxy_expect="192.0.2.7",
        )
        route = ROOT + "/slot/v1/quota"
        scheduled = {
            "refresh": True,
            "if_since": m.since,
            "if_proxy_id": m.spec["proxy_id"],
        }
        self.expect(401, "POST", route, scheduled, admin=False)
        self.expect(409, "POST", route, scheduled | {"if_since": m.since + 1})
        self.expect(409, "POST", route, scheduled | {"if_proxy_id": None})
        self.expect(409, "POST", route, scheduled | {"if_proxy_id": "other"})
        with m.connection():
            self.expect(409, "POST", route, scheduled)
        for mode, key in (("demo", None), ("deepseek", UPSTREAM)):
            other = self.registry.add(mode, mode, key)
            self.expect(
                409,
                "POST",
                f"{ROOT}/{other.spec['id']}/v1/quota",
                {"refresh": True, "if_since": other.since, "if_proxy_id": None},
            )
        self.assertEqual(self.guest.calls, [])
        self.expect(200, "POST", route, scheduled)
        self.assertEqual(len(self.guest.calls), 1)
        verb, path, headers, body = self.guest.calls[0]
        self.assertEqual((verb, path), ("POST", "/v1/quota"))
        self.assertEqual(json.loads(body), {"refresh": True, "scheduled": True})
        self.assertEqual(headers.get_all("x-api-key"), [m.spec["key"]])
        self.assertNotIn("X-Slot-Admin", headers)
        self.assertNotIn("fixture-proxy", str(headers))
        # A manual refresh is unchanged, even with an active terminal lease.
        with m.connection():
            self.expect(
                200,
                "POST",
                route,
                {"refresh": True},
                headers=[("X-Orbit-Quota-Mode", "scheduled")],
            )
        self.assertEqual(json.loads(self.guest.calls[-1][3]), {"refresh": True})
        self.assertNotIn("X-Orbit-Quota-Mode", self.guest.calls[-1][2])

    def test_controller_rejects_ambiguous_or_guest_only_scheduled_flags(self):
        m = self.registry.add("native", "native")
        route = ROOT + "/slot/v1/quota"
        scheduled = {"refresh": True, "if_since": m.since, "if_proxy_id": None}
        for bad in (
            {"refresh": True, "scheduled": True},
            {"refresh": True, "if_since": m.since},
            {"refresh": True, "if_proxy_id": None},
            scheduled | {"if_proxy_id": ""},
            scheduled | {"if_proxy_id": False},
            scheduled | {"if_since": True},
            scheduled | {"if_since": 0},
            scheduled | {"if_since": 2**53},
            scheduled | {"refresh": 1},
            scheduled | {"scheduled": True},
            b'{"refresh":true,"if_since":1,"if_since":1,"if_proxy_id":null}',
        ):
            self.expect(400, "POST", route, bad)
        self.expect(400, "POST", route + "?scheduled=true", scheduled)
        self.expect(400, "POST", route, scheduled, headers=[("X-Session-ID", SESSION)])
        self.assertEqual(self.guest.calls, [])
        self.expect(200, "POST", route, scheduled)
        self.assertEqual(
            json.loads(self.guest.calls[-1][3]), {"refresh": True, "scheduled": True}
        )

    def test_quota_and_telemetry_use_only_selected_guest_credentials(self):
        self.finish(self.reserve())
        self.finish(self.reserve("second"))
        policy = dict.fromkeys(worker.PRIVACY_FLAGS, True) | {"revision": 3}
        for slot in ("slot", "slot2"):
            for path, data in (
                ("/v1/quota", {"refresh": True}),
                ("/v1/telemetry", policy),
            ):
                for method, payload in (("GET", None), ("POST", data)):
                    self.expect(
                        200,
                        method,
                        ROOT + "/" + slot + path,
                        payload,
                        headers=[
                            ("Cookie", "unused"),
                            ("Authorization", "Bearer ignored"),
                        ],
                    )
                    verb, target, headers, body = self.guest.calls[-1]
                    self.assertEqual((verb, target), (method, path))
                    self.assertEqual(json.loads(body) if body else None, payload)
                    self.assertTrue(
                        headers["x-api-key"] == self.registry.select(slot).spec["key"]
                    )
                    for name in (
                        "X-Slot-Admin",
                        "Cookie",
                        "Authorization",
                        "X-Session-ID",
                    ):
                        self.assertNotIn(name, headers)
        self.assertEqual(len(self.guest.calls), 8)

    def test_dispatch_is_admin_only_versioned_and_independent_of_power(self):
        self.finish(self.reserve(mode="native"))
        self.finish(self.reserve("demo", mode="demo"))
        path = ROOT + "/slot/v1/dispatch"
        data = {"enabled": False, "revision": 123}
        for method, body in (("GET", None), ("POST", data)):
            self.expect(401, method, path, body, admin=False)
            self.expect(404, method, ROOT + "/slot2/v1/dispatch", body)
            self.expect(400, method, path + "?slot=slot2", body)
            self.expect(400, method, path, body, headers=[("X-Session-ID", SESSION)])
            self.expect(403, method, path, body, headers=[("Sec-Fetch-Site", "cross-site")])
        for invalid in (
            {"enabled": False},
            data | {"revision": True},
            data | {"revision": -1},
            data | {"enabled": "yes"},
            data | {"other": "test"},
            b'{"revision":1,"revision":2,"enabled":false}',
        ):
            self.expect(400, "POST", path, invalid)
        self.assertEqual(self.guest.calls, [])
        self.expect(200, "GET", path)
        self.expect(200, "POST", path, data)
        self.assertEqual(self.registry.admin_slots()[0]["dispatch"], {"enabled": False, "revision": 124})
        self.assertNotIn("dispatch", self.registry.public()[0])
        self.assertNotIn("dispatch", self.registry.admin_slots()[1])
        self.assertEqual([r[1] for r in self.guest.calls], ["/v1/dispatch"] * 2)
        self.assertEqual(json.loads(self.guest.calls[-1][-1]), data)
        self.assertEqual(self.registry.select("slot").state, "ready")

    def test_dispatch_snapshot_never_applies_to_a_new_process_or_after_a_lost_write(self):
        self.finish(self.reserve(mode="native"))
        machine = self.registry.select("slot")
        path = ROOT + "/slot/v1/dispatch"
        first = {"enabled": True, "revision": 123}
        self.expect(200, "GET", path)
        self.assertEqual(self.registry.admin_slots()[0]["dispatch"], first)
        early = machine.begin_dispatch(False)
        self.guest.dispatch = (503, b'{"private":1}')
        self.expect(503, "POST", path, first | {"enabled": False})
        machine.finish_dispatch(early, first)
        self.assertNotIn("dispatch", self.registry.admin_slots()[0])
        for raw in (
            b'{"enabled":false,"revision":123}',
            b'{"enabled":true,"revision":124}',
            b'{"enabled":false,"revision":124,"secret":"bad"}',
            b'{"enabled":false,"revision":true}',
            b'{"enabled":false,"enabled":true,"revision":124}',
            b'{"enabled":false,"revision":9007199254740992}',
        ):
            self.guest.dispatch = (200, raw)
            self.expect(502, "POST", path, first | {"enabled": False})
            self.assertNotIn("dispatch", self.registry.admin_slots()[0])
        generation = machine.begin_dispatch(False)
        machine.finish_dispatch(generation, {"enabled": False, "revision": 124})
        machine.finish_dispatch(generation, first)
        self.assertFalse(self.registry.admin_slots()[0]["dispatch"]["enabled"])
        machine.since += 1
        machine.finish_dispatch(generation, first)
        self.assertNotIn("dispatch", self.registry.admin_slots()[0])

    def test_quota_and_telemetry_reject_untrusted_or_ambiguous_control(self):
        self.finish(self.reserve())
        policy = dict.fromkeys(worker.PRIVACY_FLAGS, True) | {"revision": 0}
        for path, data in (("/v1/quota", {"refresh": True}), ("/v1/telemetry", policy)):
            route = ROOT + "/slot" + path
            for method, payload in (("GET", None), ("POST", data)):
                self.expect(401, method, route, payload, admin=False)
                self.expect(400, method, route + "?slot=other", payload)
                for name in (
                    "X-Session-ID",
                    "X-Conversation-ID",
                    "X-Claude-Code-Session-ID",
                ):
                    self.expect(400, method, route, payload, headers=[(name, SESSION)])
            self.expect(404, "DELETE", route)
            self.expect(413, "POST", route, b" " * 4097)
            for bad in ([], data | {"slot": "other"}, b'{"revision":0,"revision":1}'):
                self.expect(400, "POST", route, bad)
        for bad in (
            {},
            {"refresh": False},
            {"refresh": 1},
            {"refresh": "true"},
            b'{"refresh":true,"refresh":true}',
        ):
            self.expect(400, "POST", ROOT + "/slot/v1/quota", bad)
        for bad in (
            {"revision": -1},
            {"revision": True},
            {"revision": 2**53},
            {"disable_telemetry": 1},
            {"disable_error_reporting": "true"},
        ):
            self.expect(400, "POST", ROOT + "/slot/v1/telemetry", policy | bad)
        self.assertEqual(self.guest.calls, [])

    def test_login_routes_reach_the_guest_without_a_conversation_selector(self):
        self.finish(self.reserve())
        self.finish(self.reserve("second"))
        attempt = "0123456789abcdef" * 2
        cases = [
            ("GET", "", None),
            ("POST", "", {"email": ""}),
            ("POST", "", {"email": "owner@example.test"}),
            ("POST", "/code", {"code": "oauth-code#state"}),
            ("POST", "", {"email": "owner@example.test", "browser": True}),
            ("POST", "/code", {"code": "123456", "attempt": attempt}),
            ("POST", "/cancel", {"attempt": attempt}),
        ]
        self.assertEqual(self.guest.calls, [])
        for slot in ("slot", "slot2"):
            prefix = ROOT + f"/{slot}/v1/login"
            for method, action, payload in cases:
                result = self.expect(
                    200,
                    method,
                    prefix + action,
                    payload,
                    headers=[("Cookie", "unused"), ("Authorization", "Bearer ignored")],
                )
                self.assertEqual(result, {})
                verb, path, headers, body = self.guest.calls[-1]
                self.assertEqual((verb, path), (method, "/v1/login" + action))
                self.assertEqual(json.loads(body) if body else None, payload)
                self.assertTrue(
                    headers["x-api-key"] == self.registry.select(slot).spec["key"]
                )
                for name in ("X-Slot-Admin", "Cookie", "Authorization", "X-Session-ID"):
                    self.assertNotIn(name, headers)
        self.assertEqual(len(self.guest.calls), 2 * len(cases))

    def test_login_rejects_wrong_authority_routes_and_session_selectors(self):
        self.finish(self.reserve())
        prefix = ROOT + "/slot/v1/login"
        attempt = "a" * 32
        key = self.registry.select("slot").spec["key"]
        for method, action, payload in (
            ("GET", "", None),
            ("POST", "", {"email": ""}),
            ("POST", "/code", {"code": "123456", "attempt": attempt}),
            ("POST", "/cancel", {"attempt": attempt}),
        ):
            route = prefix + action
            self.expect(
                401,
                method,
                route,
                payload,
                admin=False,
                headers=[("X-Api-Key", key), ("Authorization", "Bearer " + key)],
            )
            self.expect(
                403, method, route, payload, headers=[("Origin", "https://other.test")]
            )
            self.expect(
                400, method, route, payload, headers=[("X-Session-ID", SESSION)]
            )
            self.expect(400, method, route + "?session=" + SESSION, payload)
            self.expect(404, "DELETE", route)
        for action in ("/code", "/cancel"):
            self.expect(404, "GET", prefix + action)
            self.expect(404, "POST", prefix + action + "/extra", {})
            self.expect(404, "POST", prefix + action + "/", {})
        self.assertEqual(self.guest.calls, [])

    def test_login_rejects_ambiguous_requests_before_contacting_the_guest(self):
        self.finish(self.reserve())
        prefix = ROOT + "/slot/v1/login"
        email = "owner@example.test"
        attempt = "a" * 32
        cases = [
            ("", {}),
            ("", {"email": "", "browser": True}),
            ("", {"email": "invalid", "browser": True}),
            ("", {"email": email, "browser": False}),
            ("", {"email": email, "browser": 1}),
            ("", {"email": email, "browser": None}),
            ("", {"email": email, "slot": "slot2"}),
            ("", b'{"email":"","email":"owner@example.test"}'),
            ("/code", {"code": "fixture", "slot": "slot2"}),
            ("/code", rb'{"code":"fixture","co\u0064e":"other"}'),
            ("/cancel", {"attempt": attempt, "code": "fixture"}),
            ("/cancel", {}),
            ("/cancel", [attempt]),
        ]
        for bad in (None, True, 12, "", " ", "x\n", "é", "x\x7f", "a" * 4097):
            cases.append(("/code", {"code": bad}))
        for bad in (None, True, 12, "", "A" * 32, "f" * 31, "a" * 33, "x" * 32):
            cases.append(("/cancel", {"attempt": bad}))
            cases.append(("/code", {"attempt": bad, "code": "fixture"}))
        for action, body in cases:
            result = self.expect(400, "POST", prefix + action, body)
            error = json.dumps(result)
            for secret in (email, "fixture", attempt):
                self.assertNotIn(secret, error)
        self.assertEqual(self.guest.calls, [])
        raw = (
            b'{"code":"'
            + rb"\u0061" * 4096
            + b'","attempt":"'
            + attempt.encode()
            + b'"}'
        )
        self.expect(200, "POST", prefix + "/code", raw)
        self.assertEqual(self.guest.calls[-1][3], raw)
        self.expect(413, "POST", prefix + "/code", raw + b" " * 8192)
        self.assertEqual(len(self.guest.calls), 1)

    def test_login_guest_error_cannot_echo_credentials_or_headers(self):
        self.finish(self.reserve())

        def echo_error(handler):
            raw = handler.rfile.read(int(handler.headers["Content-Length"]))
            handler.send_response(409)
            handler.send_header("Content-Length", str(len(raw)))
            handler.send_header("X-Request-ID", "fixture-only-code")
            handler.end_headers()
            handler.wfile.write(raw)

        with patch.object(Guest, "do_POST", echo_error):
            result = self.expect(
                409, "POST", ROOT + "/slot/v1/login/code", {"code": "fixture-only-code"}
            )
        self.assertNotIn("fixture-only-code", json.dumps(result))

    def test_unknown_guest_paths_and_ambiguous_session_headers_stop_at_worker(self):
        self.finish(self.reserve())
        prefix = ROOT + "/slot/v1"
        self.expect(404, "GET", prefix + "/messages")
        self.expect(404, "POST", prefix + "/runtime", {})
        self.expect(404, "POST", prefix + "/messages/../admin", {})
        for values in (["not/a-session"], [SESSION, SESSION]):
            self.expect(
                400,
                "POST",
                prefix + "/messages",
                {},
                headers=[("X-Session-ID", value) for value in values],
            )
        self.assertEqual(self.guest.calls, [])

    def test_guest_receives_only_one_typed_conversation_selector(self):
        self.finish(self.reserve())
        prefix = ROOT + "/slot/v1/"
        names = ("X-Session-ID", "X-Conversation-ID", "X-Claude-Code-Session-ID")
        label = "user.123_session:@+-"
        cases = [([(name, label)], "X-Conversation-ID", label) for name in names] + [
            ([(name, label) for name in names], "X-Conversation-ID", label),
            ([(name, SESSION) for name in names], "X-Session-ID", SESSION),
            ([("X-Conversation-ID", SESSION)], "X-Conversation-ID", SESSION),
            ([("X-Session-ID", "z" * 128)], "X-Conversation-ID", "z" * 128),
        ]
        # A broken guest echoing a label as X-Session-ID must not expose it.
        self.guest.session = label
        for route in ("messages", "chat/completions", "responses"):
            for fields, name, value in cases:
                self.expect(200, "POST", prefix + route, {}, headers=fields)
                guest = self.guest.calls.pop()[2]
                self.assertEqual(guest.get_all(name), [value])
                for other in names:
                    if other != name:
                        self.assertNotIn(other, guest)

    def test_guest_labels_reject_conflicts_duplicates_and_non_inference_routes(self):
        self.finish(self.reserve())
        prefix = ROOT + "/slot/v1/"
        names = ("X-Session-ID", "X-Conversation-ID", "X-Claude-Code-Session-ID")
        for name in names:
            for bad in ("", "a b", "a/b", "a,b", "a%20b", "é", "b" * 129):
                self.expect(400, "POST", prefix + "messages", {}, headers=[(name, bad)])
            self.expect(
                400, "POST", prefix + "messages", {}, headers=[(name, "same")] * 2
            )
            for method, path in (
                ("GET", prefix + "usage"),
                ("GET", prefix + "runtime"),
                ("POST", prefix + "sessions"),
                ("POST", ROOT + "/slot/ticket"),
            ):
                self.expect(400, method, path, {}, headers=[(name, "conv-1")])
        for a, b in ((0, 1), (0, 2), (1, 2)):
            self.expect(
                400,
                "POST",
                prefix + "messages",
                {},
                headers=[(names[a], SESSION), (names[b], "conv-1")],
            )
        self.assertEqual(self.guest.calls, [])
        self.assertEqual(self.server.tickets, {})

    def test_large_inline_attachments_are_limited_to_inference_routes(self):
        self.finish(self.reserve())
        prefix = ROOT + "/slot/v1/"
        body = {"content": "x" * (4 * 1024 * 1024)}
        for path in ("messages", "chat/completions", "responses"):
            self.expect(200, "POST", prefix + path, body)
            _, forwarded, _, data = self.guest.calls.pop()
            self.assertEqual(forwarded, "/v1/" + path)
            self.assertTrue(json.loads(data) == body)

        # Issue the length alone, without sending a large body. A request
        # exceeding its budget must fail before trying to read the body.
        for path, limit in (
            (prefix + "messages", 32 * 1024 * 1024),
            (prefix + "chat/completions", 32 * 1024 * 1024),
            (prefix + "responses", 32 * 1024 * 1024),
            (prefix + "sessions", 4 * 1024 * 1024),
            (prefix + "slots", 4 * 1024 * 1024),
            (ROOT, 4096),
        ):
            with closing(
                http.client.HTTPConnection(
                    "127.0.0.1", self.server.server_port, timeout=5
                )
            ) as conn:
                conn.putrequest("POST", path)
                conn.putheader("X-Slot-Admin", self.server.token)
                conn.putheader("Content-Length", str(limit + 1))
                conn.endheaders()
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 413)
        self.assertFalse(self.guest.calls)


class PersistentGuest(BaseHTTPRequestHandler):
    """HTTP/1.1 fixture. TCP peer ports identify the actual SSH-side connections."""

    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    first = b"data: one\n\n"
    last = b"data: two\n\n"

    def log_message(self, *_):
        pass

    def handle(self):
        peer = self.client_address[1]
        self.server.peers[peer] = (self.connection, threading.Event())
        try:
            super().handle()
        except ConnectionError:
            pass
        finally:
            self.server.peers[peer][1].set()

    def respond(self):
        action = self.path.partition("?")[2]
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.calls.append((self.client_address[1], action, self.headers, body))
        if action == "lost":
            self.close_connection = True
            return
        if action == "stall":
            self.server.release.wait(6)
            self.close_connection = True
            return
        self.send_response({"conflict": 409, "expired": 410}.get(action, 200))
        self.send_header("X-Should-Retry", "true")
        if action in ("stream", "truncated-stream"):
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-Session-ID", SESSION)
            self.send_header("X-Orbit-History", "imported")
            self.end_headers()
            for piece in (self.first, self.last):
                self.wfile.write(b"%x\r\n" % len(piece) + piece + b"\r\n")
                self.wfile.flush()
                if action == "truncated-stream":
                    self.close_connection = True
                    return
                if piece == self.first and not self.server.release.wait(6):
                    self.close_connection = True
                    return
            self.wfile.write(b"0\r\n\r\n")
            return
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "20" if action == "short" else "2")
        if action == "short":
            self.close_connection = True
        if action == "ambiguous":
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.write(b"{}")

    do_GET = do_POST = respond


class GuestPoolTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(fleet.vm, "STATE", root))
        self.guest = self.make_guest()
        self.registry = fleet.Fleet(root / "console")
        self.addCleanup(self.registry.close)
        self.addCleanup(self.guest.release.set)
        self.m = self.machine("first")
        self.server = self.enterContext(serving(worker.Server(self.registry)))

    def make_guest(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), PersistentGuest)
        server.calls, server.peers, server.release = [], {}, threading.Event()
        return self.enterContext(serving(server))

    def machine(self, name):
        m = self.registry.add(name, "demo", start=False)
        m.state, m.since, m.port = "ready", 1, self.guest.server_port
        m.process = SimpleNamespace(poll=lambda: None)
        m.snapshot = None
        return m

    @contextmanager
    def response(self, action="", machine=None, body=b"{}"):
        machine = machine or self.m
        path = f"{ROOT}/{machine.spec['id']}/v1/messages?{action}"
        with closing(
            http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        ) as conn:
            conn.request(
                "POST",
                path,
                body,
                {
                    "X-Slot-Admin": self.server.token,
                    "X-Api-Key": "outside",
                    "X-Orbit-Keepalive": "120",
                },
            )
            with conn.getresponse() as response:
                yield response

    def post(self, action="", machine=None, status=200):
        machine = machine or self.m
        with self.response(action, machine) as response:
            self.assertEqual(response.status, status)
            self.assertEqual(response.version, 10)
            json.loads(response.read())
        with machine.idle:
            self.assertTrue(
                machine.idle.wait_for(lambda: not machine.active, timeout=2)
            )
        return self.guest.calls[-1][0] if self.guest.calls else None

    def test_reuses_only_the_same_machine_and_tunnel_generation(self):
        other = self.machine("second")
        a = self.post()
        b = self.post(machine=other)
        self.assertNotEqual(a, b)
        self.assertEqual(self.post(), a)
        self.assertEqual(self.post(machine=other), b)
        for peer, _, headers, _ in self.guest.calls:
            owner = self.m if peer == a else other
            self.assertTrue(headers["X-Api-Key"] == owner.spec["key"])
            self.assertNotIn("X-Slot-Admin", headers)
            self.assertNotIn("X-Orbit-Keepalive", headers)
        self.m.process = SimpleNamespace(poll=lambda: None)
        c = self.post()
        self.assertNotEqual(c, a)
        self.assertTrue(self.guest.peers[a][1].wait(2))
        self.m.since += 1
        d = self.post()
        self.assertNotEqual(d, c)
        self.assertTrue(self.guest.peers[c][1].wait(2))
        new_guest = self.make_guest()
        self.m.port = new_guest.server_port
        self.post()
        self.assertEqual(len(new_guest.calls), 1)
        self.assertTrue(self.guest.peers[d][1].wait(2))
        other.stop()
        other.thread.join(2)
        self.assertTrue(self.guest.peers[b][1].wait(2))
        self.registry.close()
        self.assertTrue(new_guest.peers[new_guest.calls[0][0]][1].wait(2))

    def test_tool_expiry_and_conflict_are_never_retried(self):
        for action, status in (("expired", 410), ("conflict", 409), ("ok", 200)):
            with self.response(action) as response:
                self.assertEqual(response.status, status)
                self.assertEqual(
                    response.headers.get_all("X-Should-Retry"),
                    ["false"] if status != 200 else None,
                )
                response.read()
        self.assertEqual(len(self.guest.calls), 3)

    def test_chunked_first_delta_is_immediate_and_busy_stream_is_not_shared(self):
        original = self.post()
        with self.response("stream") as response:
            self.assertEqual(self.guest.calls[-1][0], original)
            self.assertEqual(response.getheader("X-Session-ID"), SESSION)
            self.assertEqual(response.getheader("X-Orbit-History"), "imported")
            self.assertTrue(response.chunked)
            self.assertIsNone(response.getheader("Content-Length"))
            self.assertEqual(response.getheader("Connection"), "close")
            # The guest cannot send its final chunk until this test releases it.
            first = PersistentGuest.first
            self.assertEqual(response.read(len(first)), first)
            with self.response("parallel") as other:
                self.assertEqual(other.read(), b"{}")
                self.assertNotEqual(self.guest.calls[-1][0], original)
            with self.m.idle:
                self.assertTrue(self.m.idle.wait_for(lambda: self.m.active == 1, 2))
            self.guest.release.set()
            self.assertEqual(response.read(), PersistentGuest.last)
        self.assertEqual(self.post(), original)

    def test_truncated_guest_stream_is_not_a_clean_eof_or_replayed(self):
        with self.response("truncated-stream") as response:
            self.assertTrue(response.chunked)
            self.assertEqual(response.read1(), PersistentGuest.first)
            with self.assertRaises(http.client.IncompleteRead):
                response.read()
        peer = self.guest.calls[-1][0]
        self.assertNotEqual(self.post(), peer)
        self.assertEqual([row[1] for row in self.guest.calls], ["truncated-stream", ""])

    def test_retirement_drains_active_stream_without_putting_its_socket_back(self):
        with self.response("stream") as response:
            first = PersistentGuest.first
            self.assertEqual(response.read(len(first)), first)
            peer = self.guest.calls[0][0]
            self.m.stop(shutdown=True)
            self.assertEqual(self.m.state, "stopping")
            with self.response() as denied:
                self.assertEqual(denied.status, 503)
                denied.read()
            self.guest.release.set()
            self.assertEqual(response.read(), PersistentGuest.last)
        self.m.thread.join(2)
        self.assertEqual(self.m.state, "stopped")
        self.assertTrue(self.guest.peers[peer][1].wait(2))

    def test_replaces_peer_fin_or_unsolicited_data_before_sending(self):
        for dirty in (False, True):
            with self.subTest(dirty=dirty):
                peer = self.post()
                sock, done = self.guest.peers[peer]
                if dirty:
                    sock.sendall(b"unexpected")
                else:
                    sock.shutdown(socket.SHUT_RDWR)
                    self.assertTrue(done.wait(2))
                self.assertNotEqual(self.post(), peer)
                self.assertTrue(done.wait(2))

    def test_no_replay_after_a_post_or_reuse_after_partial_or_ambiguous_body(self):
        peer = self.post()
        self.assertEqual(self.post("lost", status=502), peer)
        self.assertEqual([action for _, action, *_ in self.guest.calls], ["", "lost"])
        self.assertNotEqual(self.post(), peer)
        with (
            self.response("short") as response,
            self.assertRaises(http.client.IncompleteRead),
        ):
            response.read()
        with self.m.idle:
            self.assertTrue(self.m.idle.wait_for(lambda: not self.m.active, 2))
        self.assertEqual(len(self.m._guest_pool._idle), 0)
        self.post("ambiguous", status=502)
        self.assertEqual(len(self.m._guest_pool._idle), 0)
        with self.m.connection(http=True) as pool:
            with pool.response("GET", "/v1/models", None, {}) as response:
                self.assertEqual(response.read1(1), b"{")
            self.assertEqual(len(pool._idle), 0)
            with pool.response("POST", "/v1/messages?stream", b"{}", {}) as response:
                response.close()
            self.guest.release.set()
            self.assertEqual(len(pool._idle), 0)

    def test_timeout_never_replays_and_dead_process_gets_no_secret(self):
        with patch.object(guest_http, "RESPONSE_SECONDS", 0.5):
            self.post("stall", status=504)
        self.guest.release.set()
        self.assertEqual(len(self.guest.calls), 1)
        self.assertEqual(len(self.m._guest_pool._idle), 0)
        # First poll allows the lease, second notices SSH exited during connect.
        answers = iter((None, 1))
        self.m.process = SimpleNamespace(poll=lambda: next(answers))
        self.post("stale", status=502)
        self.assertEqual(len(self.guest.calls), 1)
        self.m.process = SimpleNamespace(poll=lambda: None)
        self.m.port = None
        with (
            self.assertRaises(http.client.NotConnected),
            self.m.connection(http=True),
        ):
            self.fail("an unbound guest must not default to HTTP port 80")

    def test_idle_bound_and_automatic_expiry_without_another_request(self):
        with (
            patch.object(guest_http, "IDLE_SECONDS", 0.4),
            self.m.connection(http=True) as pool,
        ):
            with ExitStack() as stack:
                responses = [
                    stack.enter_context(pool.response("GET", "/v1/models", None, {}))
                    for _ in range(guest_http.MAX_IDLE + 2)
                ]
                for response in responses:
                    self.assertEqual(response.read(), b"{}")
            self.assertEqual(len(pool._idle), guest_http.MAX_IDLE)
            for _, done in self.guest.peers.values():
                self.assertTrue(done.wait(2))
            self.assertEqual(len(pool._idle), 0)

    def test_slow_idle_reap_does_not_block_a_healthy_stream(self):
        peer = self.post()
        pool = self.m._guest_pool
        entered, release = threading.Event(), threading.Event()
        retired = []

        def slow_close():
            retired.append(True)
            entered.set()
            self.assertTrue(release.wait(5))

        # Simulate the timer finding an expired relay alongside a fresh one.
        with pool._lock:
            timer = pool._timer
            timer.cancel()
            pool._idle.appendleft((0, SimpleNamespace(close=slow_close), 0))
        with ThreadPoolExecutor(max_workers=2) as threads:
            expiry = threads.submit(timer.function, *timer.args)
            try:
                self.assertTrue(entered.wait(2))
                request = threads.submit(self.post)
                self.assertEqual(request.result(timeout=2), peer)
            finally:
                release.set()
            expiry.result(timeout=2)
        self.assertEqual(retired, [True])

    def test_api_is_buffered_but_early_terminal_bytes_reach_the_raw_socket(self):
        body = b'{"input":"' + b"x" * 65536 + b'"}'
        seen = []
        original = worker.Handler.body

        def capture(handler, limit):
            seen.append(isinstance(handler.rfile, io.BufferedReader))
            return original(handler, limit)

        with (
            patch.object(worker.Handler, "body", capture),
            self.response(body=body) as response,
        ):
            self.assertEqual(response.read(), b"{}")
        self.assertEqual(seen, [True])
        self.assertTrue(self.guest.calls[0][3] == body)
        ticket = self.server.ticket(self.m)
        path = f"/terminal/slot?ticket={ticket}&cols=80&rows=25"
        request = (
            f"GET {path} HTTP/1.1\r\nHost: {self.server.permit}\r\n"
            f"Origin: http://{self.server.permit}\r\n\r\n"
        ).encode()

        def raw(handler, *_):
            handler.connection.settimeout(1)
            packet = handler.connection.recv(5, socket.MSG_WAITALL)
            handler.reply({"raw": packet == b"early"})

        with (
            patch("tui.serve_terminal", raw),
            socket.create_connection(self.server.server_address, timeout=3) as s,
        ):
            s.sendall(request + b"early")
            with http.client.HTTPResponse(s) as result:
                result.begin()
                self.assertEqual(json.load(result), {"raw": True})


class LifecycleTest(unittest.TestCase):
    """Only run the temporary script below, never the real VM launcher."""

    LAUNCHER = r'''
import json, os, signal, subprocess, sys, time
from pathlib import Path

signal.alarm(12)
root = Path(os.environ["SLOT_VM_HOME"]) / "vm" / os.environ["SLOT_INSTANCE"]
if sys.argv[1] == "stop":
    with (root / "stop").open("a") as dest:
        dest.write("stop\n")
    sys.exit(0)

(root / "entered").touch()
if (root / "download").exists() or (root / "hold-pipe").exists():
    # This writer inherits stdout, ignores TERM and survives its parent.
    subprocess.Popen([sys.executable, "-B", "-c", """
import os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
root = Path(os.environ["SLOT_VM_HOME"]) / "vm" / os.environ["SLOT_INSTANCE"]
(root / "group").write_text(str(os.getpgrp()))
with (root / "disk.part").open("wb", buffering=0) as dest:
    for _ in range(500):
        dest.write(b"x")
        time.sleep(.02)
"""])
    while not (root / "disk.part").exists():
        time.sleep(.01)
    if (root / "crash").exists():
        sys.exit(1)
    if (root / "download").exists():
        time.sleep(10)
        sys.exit(1)

if not (root / "attached").exists():
    print("@slot:poweron", flush=True)
    assert sys.stdin.buffer.readline() == b"start\n"
    (root / "lima.yaml").touch()
if (root / "fail").exists():
    sys.exit(1)
if (root / "provision").exists():
    time.sleep(10)
print(("0.0" if (root / "wrong-version").exists() else "CLI_VERSION") + " (Claude Code)", flush=True)
if not (root / "missing-digest").exists():
    print("@slot:verified " + ("0"*64 if (root / "wrong-digest").exists() else "CLI_DIGEST"), flush=True)
print("@slot:config", flush=True)
config = sys.stdin.buffer.readline()
if config:
    (root / "configured").touch()
assert json.loads(config)["client_key"].startswith("slot-")
if (root / "paused").exists():
    print('@slot:dispatch {"enabled":false,"revision":87}', flush=True)
print("@slot:ready", flush=True)
sys.stdin.buffer.read()
(root / "eof").touch()
'''

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "vm.py").write_text(
            self.LAUNCHER.replace("CLI_VERSION", fleet.CLI_VERSION).replace(
                "CLI_DIGEST", fleet.CLI_SHA
            )
        )
        self.enterContext(patch.object(fleet.vm, "BASE", self.root))
        self.enterContext(patch.object(fleet.vm, "STATE", self.root))
        self.enterContext(
            patch.object(
                fleet,
                "slot_env",
                lambda slot: {
                    "SLOT_INSTANCE": slot,
                    "SLOT_VM_HOME": str(self.root),
                    "HOME": str(self.root),
                    "PATH": "/usr/bin:/bin",
                },
            )
        )
        self.capture = self.enterContext(patch("offline.capture", return_value={}))
        self.registry = fleet.Fleet(self.root / "console")
        self.addCleanup(self.registry.close)

    def machine(self, *flags, mode="demo"):
        name = "local-" + str(len(self.registry.machines))
        m = self.registry.add(name, mode, start=False)
        folder = self.root / "vm" / m.spec["id"]
        folder.mkdir(parents=True)
        for flag in flags:
            (folder / flag).touch()
        return m, folder

    def until(self, predicate):
        deadline = time.monotonic() + 4
        while not predicate():
            if time.monotonic() > deadline:
                self.fail("temporary launcher did not reach the expected state")
            time.sleep(0.01)

    def test_cancel_or_crash_reaps_the_group_despite_inherited_pipe(self):
        for crash in (False, True):
            with self.subTest(crash=crash):
                m, folder = self.machine("download")
                if crash:
                    (folder / "crash").touch()
                partial = folder / "disk.part"
                m.start()
                self.until(partial.exists)
                group = int((folder / "group").read_text())
                self.assertNotEqual(group, os.getpgrp())
                if not crash:
                    self.assertEqual(group, m.process.pid)
                    self.assertTrue(self.registry.installer.locked())
                    m.stop()
                m.thread.join(4)
                self.assertFalse(m.thread.is_alive())
                self.assertEqual(m.state, "error" if crash else "stopped")
                self.assertIsNone(m.process)
                self.assertFalse(self.registry.installer.locked())
                size = partial.stat().st_size
                time.sleep(0.15)
                self.assertEqual(partial.stat().st_size, size)
                self.assertFalse((folder / "stop").exists())

    def test_queued_cancel_never_touches_existing_guest(self):
        m, folder = self.machine("lima.yaml")
        with self.registry.installer:
            m.start()
            m.stop()
            m.thread.join(2)
            self.assertEqual(m.state, "stopped")
        self.assertFalse((folder / "entered").exists())
        self.assertFalse((folder / "stop").exists())

    def test_verified_boot_dispatch_is_admin_only_and_scoped_to_one_launch(self):
        m, folder = self.machine("paused", mode="native")
        m.start()
        self.until(lambda: m.state == "ready")
        self.assertEqual(self.registry.admin_slots()[0]["dispatch"], {"enabled": False, "revision": 87})
        self.assertNotIn("dispatch", m.public())
        m.stop()
        self.until(lambda: m.state == "stopped")
        self.assertNotIn("dispatch", self.registry.admin_slots()[0])
        (folder / "paused").rename(folder / "old-boot")
        m.start()
        self.until(lambda: m.state == "ready")
        self.assertNotIn("dispatch", self.registry.admin_slots()[0])

    def test_cli_pin_required_before_config_and_scoped_to_ready_boot(self):
        for reason in ("missing-digest", "wrong-version", "wrong-digest"):
            with self.subTest(reason=reason):
                m, folder = self.machine(reason)
                m.start()
                self.until(lambda m=m: m.state == "error")
                self.assertIn("原版校验失败", m.detail)
                self.assertFalse((folder / "configured").exists())
                self.assertIsNone(m.public()["cli_sha256"])
        m, folder = self.machine()
        m.start()
        self.until(lambda: m.state == "ready")
        self.assertEqual(m.public()["cli_sha256"], fleet.CLI_SHA)
        self.assertTrue((folder / "configured").is_file())
        m.stop()
        self.until(lambda: m.state == "stopped")
        self.assertIsNone(m.public()["cli_sha256"])
        (folder / "missing-digest").touch()
        m.start()
        self.until(lambda: m.state == "error")
        self.assertIsNone(m.public()["cli_sha256"])

    def test_close_drains_requests_before_snapshot_and_owned_poweroff(self):
        m, folder = self.machine("hold-pipe")
        untouched, existing = self.machine("lima.yaml")
        pending = self.registry.add("pending", "demo", reserve=True)
        m.start()
        self.until(lambda: m.state == "ready")
        with m.connection():
            with self.assertRaises(fleet.Invalid) as manual:
                m.stop()
            self.assertEqual(manual.exception.code, 409)
            shutdown = threading.Thread(target=self.registry.close, daemon=True)
            shutdown.start()
            self.until(lambda: m.state == "stopping" and untouched.closed)
            self.assertTrue(shutdown.is_alive())
            self.capture.assert_not_called()
            self.assertFalse((folder / "eof").exists())
            self.assertFalse((folder / "stop").exists())
            with self.assertRaises(fleet.Invalid), m.connection():
                pass
            with self.assertRaises(fleet.Invalid):
                untouched.start()
            with self.assertRaises(fleet.Invalid):
                self.registry.add("late", "demo")
            with self.assertRaises(fleet.Invalid):
                self.registry.finish(pending.spec["id"], True, pending.reservation_id)
        shutdown.join(4)
        self.assertFalse(shutdown.is_alive())
        self.capture.assert_called_once_with(m.port, m.spec["key"])
        self.assertEqual(m.state, "stopped")
        self.assertTrue((folder / "eof").exists())
        size = (folder / "disk.part").stat().st_size
        time.sleep(0.15)
        self.assertEqual((folder / "disk.part").stat().st_size, size)
        self.assertFalse((existing / "stop").exists())
        self.registry.close()
        self.assertEqual((folder / "stop").read_text(), "stop\n")

    def test_close_preserves_preexisting_guest_and_stops_failed_or_booting(self):
        attached, external = self.machine("lima.yaml", "attached")
        failed, provisioned = self.machine("fail")
        booting, waiting = self.machine("provision")
        attached.start()
        self.until(lambda: attached.state == "ready")
        failed.start()
        self.until(lambda: failed.state == "error")
        booting.start()
        self.until((waiting / "lima.yaml").exists)
        self.registry.close()
        self.assertTrue((external / "eof").exists())
        self.assertFalse((external / "stop").exists())
        self.assertEqual((provisioned / "stop").read_text(), "stop\n")
        self.assertEqual((waiting / "stop").read_text(), "stop\n")

    def test_managed_lima_poweron_requires_ownership_acknowledgement(self):
        _, folder = self.machine("lima.yaml")
        self.enterContext(patch.object(fleet.vm, "VM", folder))
        self.enterContext(patch.object(fleet.vm, "INSTANCE", "slot"))
        lima = self.enterContext(patch.object(fleet.vm, "lima"))
        stdin = SimpleNamespace(buffer=io.BytesIO(b""))
        self.enterContext(patch.object(fleet.vm, "sys", SimpleNamespace(stdin=stdin)))
        control = self.enterContext(redirect_stdout(io.StringIO()))
        lima.return_value.stdout = "Running\n"
        fleet.vm.prepare({}, managed=True)
        self.assertEqual(control.getvalue(), "")
        lima.return_value.stdout = "Stopped\n"
        with self.assertRaises(SystemExit):
            fleet.vm.prepare({}, managed=True)
        self.assertEqual(control.getvalue(), "@slot:poweron\n")
        stdin.buffer = io.BytesIO(b"start\n")
        fleet.vm.prepare({}, managed=True)
        self.assertEqual(
            [call.args[1] for call in lima.call_args_list],
            ["list", "list", "list", "start"],
        )


if __name__ == "__main__":
    unittest.main()
