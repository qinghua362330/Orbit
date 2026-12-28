"""The original CLI is allowed to contact the in-process fixture only."""

import json
import os
import secrets
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import attach
import mock_model
import resident
from gateway import STANDBY_TARGET, Handler, start_gateway
from runtime import cli_models
from schema import MAX_SYSTEM_BYTES, Request, digest
from test_gateway import TOOL

KEY = "slot-" + secrets.token_urlsafe(32)


class IdleConnectionTests(unittest.TestCase):
    def handler(self):
        handler = object.__new__(Handler)
        handler.relay_idle = 0
        handler.close_connection = False
        handler.raw_requestline = b"GET /previous HTTP/1.1\r\n"
        handler.rfile = Mock()
        handler.parse_request = Mock()
        return handler

    def test_idle_reset_after_a_completed_request_is_a_clean_close(self):
        handler = self.handler()
        handler.rfile.readline.side_effect = ConnectionResetError()
        handler.handle_one_request()
        self.assertTrue(handler.close_connection)
        handler.parse_request.assert_not_called()

    def test_reset_after_receiving_the_line_still_propagates(self):
        handler = self.handler()
        handler.rfile.readline.return_value = b"POST /v1/messages HTTP/1.1\r\n"
        handler.parse_request.side_effect = ConnectionResetError()
        with self.assertRaises(ConnectionResetError):
            handler.handle_one_request()
        handler.parse_request.assert_called_once()


class PoolPolicyTests(unittest.TestCase):
    def setUp(self):
        with patch.object(resident, "available_mib", return_value=1600):
            self.pool = resident.ResidentPool()

    def test_default_and_adaptive_presets_only_contain_launch_settings(self):
        opus = "claude-opus-5-6"
        pool = self.pool
        pool.discover([(opus, "Opus", "opus")])
        self.assertEqual(
            [v.model for v in pool.preferences()], ["sonnet", opus, "sonnet", opus]
        )
        saved = [
            SimpleNamespace(tokens=p.tokens, profile=p.key()[1], standby=True)
            for p in pool.preferences()
        ]
        # A named reservation is never eligible for replacement.
        saved.append(SimpleNamespace(standby=False))
        for options in (
            {"system": "private prompt"},
            {"tools": [TOOL]},
            {"model": "claude-unknown-97-1"},
        ):
            req = Request({"model": opus, **options}, prepare=True)
            self.assertIsNone(pool.observe(req, saved))
        self.assertFalse(pool.recent)
        self.assertIsNone(pool.next_blank(saved))
        body = {"model": opus, "max_tokens": 8192, "output_config": {"effort": "high"}}
        req = Request({**body, "temperature": 0.4}, prepare=True)
        self.assertIsNone(pool.observe(req, saved))
        replacement = pool.observe(req, saved)
        self.assertTrue(replacement.standby)
        saved.remove(replacement)
        self.assertEqual(pool.next_blank(saved).options(), {**body, "auto_claim": True})
        pool.reset()
        self.assertFalse(pool.recent or pool.aliases)

    def test_steady_memory_does_not_loop_between_filling_and_evicting(self):
        pool = self.pool
        ready = 0
        sizes = []
        for _ in range(12):
            pool.check_memory(800 - 130 * ready, ready)
            ready = min(ready + 1, pool.blanks)
            sizes.append(ready)
        self.assertEqual(sizes, [1] * 12)
        for recovered in (500, 700):
            pool.check_memory(230, 4)
            self.assertEqual((pool.blanks, pool.chats), (0, 1))
            pool.check_memory(recovered, 0)
            self.assertEqual((pool.blanks, pool.chats), (0, 4))
        pool.check_memory(1536)
        self.assertEqual((pool.blanks, pool.chats), (4, 4))

    def test_cgroup_headroom_takes_precedence_over_host_memory(self):
        with patch.object(
            Path,
            "read_text",
            side_effect=[
                "MemAvailable: 16777216 kB",
                str(2 << 30),
                str(1800 << 20),
            ],
        ):
            self.assertEqual(resident.available_mib(), 248)
        with patch.object(Path, "read_text", side_effect=FileNotFoundError):
            self.assertIsNone(resident.available_mib())

    def test_foreground_limit_uses_the_smaller_guest_and_linux_cgroup(self):
        root = "/sys/fs/cgroup/"
        files = {
            "/proc/meminfo": "MemTotal: 16777216 kB",
            "/proc/self/cgroup": "0::/",
            root + "cgroup.controllers": "cpu memory pids",
            root + "memory.max": "max",
            root + "cpu.max": "max 100000",
        }

        def read(path, **kw):
            if str(path) not in files:
                raise FileNotFoundError()
            return files[str(path)]

        with (
            patch.object(Path, "read_text", read),
            patch.object(
                os, "sched_getaffinity", return_value=set(range(8)), create=True
            ) as affinity,
        ):
            self.assertEqual(resident.resource_limit(), 12)
            affinity.return_value = {0}
            self.assertEqual(resident.resource_limit(), 2)
            affinity.return_value = set(range(8))
            files[root + "memory.max"] = str(2560 << 20)
            self.assertEqual(resident.resource_limit(), 4)
            files[root + "memory.max"] = str(4096 << 20)
            self.assertEqual(resident.resource_limit(), 6)
            files[root + "memory.max"] = "max"
            files[root + "cpu.max"] = "200000 100000"
            self.assertEqual(resident.resource_limit(), 4)
            files[root + "cpu.max"] = "max 100000"
            files["/proc/self/cgroup"] = "0::/system.slice/guest.service"
            files[root + "system.slice/memory.max"] = str(5120 << 20)
            files[root + "system.slice/cpu.max"] = "max 100000"
            files[root + "system.slice/guest.service/memory.max"] = "max"
            files[root + "system.slice/guest.service/cpu.max"] = "500000 100000"
            self.assertEqual(resident.resource_limit(), 8)
            files["/proc/self/cgroup"] = "0::/../../bad"
            self.assertEqual(resident.resource_limit(), 4)
            files.pop(root + "cgroup.controllers")
            self.assertEqual(resident.resource_limit(), 4)
            files[root + "memory/memory.limit_in_bytes"] = str(8192 << 20)
            files[root + "cpu/cpu.cfs_quota_us"] = "300000"
            files[root + "cpu/cpu.cfs_period_us"] = "100000"
            self.assertEqual(resident.resource_limit(), 6)
            files[root + "cpu/cpu.cfs_period_us"] = "0"
            self.assertEqual(resident.resource_limit(), 4)

    def test_foreground_growth_does_not_change_warm_targets_or_evict_pending(self):
        pool = self.pool
        pool.resources = 12
        pool.check_memory(8000)
        self.assertEqual((pool.max_turns, pool.chats, pool.blanks), (12, 4, 4))
        self.assertEqual(len(pool.preferences()), 4)
        workers = [Mock() for _ in range(16)]
        pool.members.update(workers)
        running = set(workers)
        self.assertFalse(pool.has_room(running, None, 12))
        pool.check_memory(800)
        self.assertEqual(pool.max_turns, 4)
        pool.check_memory(3072, active=2)
        self.assertEqual(pool.max_turns, 7)
        pool.check_memory(None)
        self.assertEqual(pool.max_turns, 4)
        running.remove(workers[-1])
        workers[-1].terminal = None
        self.assertTrue(pool.has_room(running, None, 12))
        self.assertFalse(pool.has_room(running, None))
        pool.check_memory(380)
        self.assertEqual((pool.max_turns, pool.blanks), (2, 0))
        pool.check_memory(190)
        self.assertEqual(pool.max_turns, 1)
        self.assertTrue(pool.has_room(running, workers[0], 1))
        self.assertEqual(pool.members, running)

    def test_retiring_clis_count_until_exit_even_when_close_failed(self):
        pool = self.pool
        workers = [Mock() for _ in range(8)]
        for worker in workers:
            worker.terminal.process.poll.return_value = None
        pool.members.update(workers)
        self.assertFalse(pool.has_room(set(), None))
        self.assertTrue(pool.has_room(set(), workers[-1]))
        workers[0].terminal = None
        self.assertFalse(pool.has_room({workers[0]}, None))
        workers[1].terminal.process.poll.return_value = 1
        self.assertTrue(pool.has_room({workers[0]}, None))
        self.assertEqual(len(pool.members), 7)


class SystemPromptTests(unittest.TestCase):
    def test_combined_utf8_budget_includes_inline_separator(self):
        base = "🌍" * (MAX_SYSTEM_BYTES // 4 - 1)
        marker = {"role": "system", "content": "ok", "output_config": {}}
        body = {
            "model": "sonnet",
            "system": base,
            "messages": [{"role": "user", "content": "hi"}, marker],
        }
        full = Request(body)
        self.assertEqual(full.system, base + "\n\nok")
        prepared = Request({"model": "sonnet", "system": full.system}, prepare=True)
        self.assertEqual(full.profile, prepared.profile)
        marker["content"] = "好"
        with self.assertRaisesRegex(ValueError, f"{MAX_SYSTEM_BYTES} UTF-8 bytes"):
            Request(body)
        with self.assertRaisesRegex(ValueError, f"{MAX_SYSTEM_BYTES} UTF-8 bytes"):
            Request({"model": "sonnet", "system": full.system + "!"}, prepare=True)

    def test_invalid_prompt_errors_distinguish_nul_and_malformed_unicode(self):
        for value, reason in (("hidden\x00", "NUL"), ("hidden\ud800", "valid UTF-8")):
            with self.assertRaisesRegex(ValueError, reason) as blocked:
                Request({"model": "opus", "system": value}, prepare=True)
            self.assertNotIn("hidden", str(blocked.exception))


class CatalogTests(unittest.TestCase):
    def test_init_fields_are_private_and_duplicates_and_modifiers_are_collapsed(self):
        entries = [
            {"value": "default", "resolvedModel": "claude-opus-5-6[1m]"},
            {"value": "opus", "resolvedModel": "claude-opus-5-6", "description": KEY},
            {"value": "claude-sonnet-4-5-20250929"},
            {"value": "opus", "resolvedModel": "claude-sonnet-4-6"},
            {"value": "sonnet[1M]", "resolvedModel": "claude-sonnet-5-6[1M]"},
            {"value": "claude-haiku-5-5", "resolvedModel": "haiku"},
            {"resolvedModel": "claude-opus-5-6 --tools Bash"},
            {"resolvedModel": "claude-user@example.com"},
            {"resolvedModel": ["claude-sonnet-5-6"]},
            None,
        ]
        self.assertEqual(
            cli_models({"models": entries, "account": {"email": KEY}}),
            (
                ("claude-opus-5-6", "Opus 5.6", "opus"),
                ("claude-sonnet-4-5-20250929", "Sonnet 4.5", None),
                ("claude-sonnet-4-6", "Sonnet 4.6", None),
                ("claude-sonnet-5-6", "Sonnet 5.6", "sonnet"),
                ("claude-haiku-5-5", "Haiku 5.5", None),
            ),
        )
        for payload in (None, {}, {"models": {}}, {"models": ["sonnet"]}):
            self.assertEqual(cli_models(payload), ())

    def test_catalog_fits_even_the_smaller_linux_worker_health_check(self):
        g = start_gateway([KEY], port=0)
        self.addCleanup(g.server_close)
        self.addCleanup(g.shutdown)
        rows = [
            {"value": "claude-abcdefghijklmnopqrstuvwx-55-55-%08d" % i}
            for i in range(128)
        ]
        g.discovered_models = cli_models({"models": rows})
        self.assertEqual(len(g.discovered_models), 24)
        self.assertLess(len(json.dumps(g.catalog()).encode()), 8192)
        g.login.on_confirmed()
        self.assertEqual(g.discovered_models, ())
        self.assertEqual([r["id"] for r in g.catalog()["data"]], list(g.models))


class Managed(unittest.TestCase):
    def setUp(self):
        self.calls = self.enterContext(
            patch.object(mock_model, "_reply", wraps=mock_model._reply)
        )
        mock = mock_model.start_mock(simulate_cache=True)
        self.addCleanup(mock.server_close)
        self.addCleanup(mock.shutdown)
        self.g = start_gateway(
            [KEY], base_url=f"http://127.0.0.1:{mock.server_port}", port=0
        )
        self.addCleanup(self.g.server_close)
        self.addCleanup(self.g.shutdown)
        self.owner = digest(KEY)

    def wait_for_pool(self, count=STANDBY_TARGET):
        self.g.refill.result(timeout=30)
        sessions = self.g.sessions(self.owner)
        blanks = [s for s in sessions if s["turns"] == 0]
        self.assertEqual(len(blanks), count)
        self.assertTrue(all(s["warm"] for s in blanks))
        self.assertTrue(all(s["standby"] == (s["turns"] == 0) for s in sessions))
        self.assertEqual(len({s["pid"] for s in blanks}), count)
        return {s["id"]: s["pid"] for s in blanks}

    def request(self, client, text, *, stream=False, identity=None, **options):
        headers = {"x-api-key": KEY}
        if identity:
            headers["X-Session-ID"] = identity
        client.request(
            "POST",
            "/v1/messages",
            json.dumps(
                {
                    "model": "sonnet",
                    "max_tokens": 4096,
                    **options,
                    "stream": stream,
                    "messages": [{"role": "user", "content": text}],
                }
            ),
            headers,
        )
        with client.getresponse() as response:
            self.assertEqual(response.status, 200)
            sid = response.getheader("X-Session-ID")
            receipt = response.getheader("X-Request-ID")
            self.assertTrue(sid and receipt)
            if stream:
                self.assertTrue(response.chunked)
                events = [
                    json.loads(line[5:])
                    for line in response
                    if line.startswith(b"data:")
                ]
                self.assertEqual(events[-1]["type"], "message_stop")
                result = "".join(e.get("delta", {}).get("text", "") for e in events)
            else:
                result = json.load(response)["content"][0]["text"]
            return sid, receipt, result

    def test_catalog_is_from_the_warm_cli_not_a_model_request(self):
        # Exercise the native catalog with the actual CLI pointed at loopback.
        # No credentials, capabilities or descriptions from initialize escape.
        self.g.mode = "live"
        self.enterContext(patch.object(resident, "available_mib", return_value=1500))
        self.g.enable_resident(self.owner)
        with closing(HTTPConnection("127.0.0.1", self.g.server_port, timeout=10)) as c:
            for _ in range(2):
                c.request("GET", "/v1/models", headers={"X-Api-Key": KEY})
                with c.getresponse() as r:
                    self.assertEqual(r.status, 200)
                    payload = json.load(r)
                catalog = {m["id"]: m for m in payload["data"]}
                self.assertEqual(payload["first_id"], payload["data"][0]["id"])
                self.assertEqual(len(catalog), len(payload["data"]))
                for alias in ("sonnet", "opus"):
                    full = catalog[alias]["resolved_model"]
                    self.assertTrue(full.startswith(f"claude-{alias}-"))
                    self.assertEqual(catalog[full]["owned_by"], "anthropic")
                    self.assertNotIn("description", catalog[full])
                    Request({"model": full}, prepare=True)
        self.calls.assert_not_called()
        self.wait_for_pool(resident.TURNS)
        with self.g.lock:
            self.assertCountEqual(
                [s.model for s in self.g.saved.values() if s.standby],
                ["sonnet", catalog["sonnet"]["resolved_model"]]
                + 2 * [catalog["opus"]["resolved_model"]],
            )
        self.calls.assert_not_called()

    def test_back_to_back_chats_use_separate_prestarted_cli_and_refill(self):
        self.g.enable_resident(self.owner)
        old = self.wait_for_pool()
        with self.g.lock:
            for s in self.g.saved.values():
                s.warm_until = time.monotonic() - 2
                s.deadline = time.monotonic() + 10
        self.g.service_actions()
        self.calls.assert_not_called()
        self.assertTrue(
            all(s["expires_in"] > 1700 for s in self.g.sessions(self.owner))
        )
        with closing(
            HTTPConnection("127.0.0.1", self.g.server_port, timeout=30)
        ) as client:
            first, _, text = self.request(client, "first", stream=True)
            self.assertEqual(text, "echo: first")
            self.assertIn(first, old)
            first_pid = old[first]
            second, _, text = self.request(client, "second")
            self.assertEqual(text, "echo: second")
            self.assertNotEqual(second, first)
            blanks = self.wait_for_pool()
            self.assertNotIn(first, blanks)
            self.assertNotIn(second, blanks)
            self.assertEqual(self.calls.call_count, 2)
            self.assertEqual(self.g.meter.report(self.owner)["totals"]["reused"], 2)
            sid, _, text = self.request(client, "history?", identity=first)
            self.assertEqual((sid, text), (first, "first\nhistory?"))
        with self.g.lock:
            terminal = self.g.saved[first]
            self.assertFalse(
                terminal.standby or terminal.auto_claim or terminal.reserved
            )
            terminal.warm_until = time.monotonic() - 2
            deadline = terminal.deadline
        self.g.service_actions()
        current = {s["id"]: s for s in self.g.sessions(self.owner)}[first]
        self.assertTrue(current["warm"])
        self.assertEqual(current["pid"], first_pid)
        self.assertEqual(deadline, terminal.deadline)
        with self.g.lock:
            terminal.deadline = time.monotonic() - 1
        self.g.service_actions()
        self.assertNotIn(first, self.g.saved)
        self.assertEqual(self.calls.call_count, 3)

    def test_four_independent_chats_reuse_exact_process_and_rebalance_blanks(self):
        self.g.mode = "live"
        self.enterContext(patch.object(resident, "available_mib", return_value=1500))
        self.g.enable_resident(self.owner)
        original = self.wait_for_pool(4)
        self.calls.assert_not_called()
        model = self.g.pool.aliases["opus"]

        def post(item):
            text, identity = item
            with closing(
                HTTPConnection("127.0.0.1", self.g.server_port, timeout=30)
            ) as c:
                return self.request(c, text, identity=identity, model=model)

        with ThreadPoolExecutor(max_workers=4) as pool:
            tags = [f"private-{n}" for n in range(4)]
            first = list(pool.map(post, [(tag, None) for tag in tags]))
            ids = [sid for sid, _, _ in first]
            self.assertEqual(len(set(ids)), 4)
            self.assertEqual(len(set(ids) & set(original)), 2)
            self.wait_for_pool(4)
            with self.g.lock:
                pids = [self.g.saved[i].terminal.process.pid for i in ids]
                self.assertEqual(
                    [s.model for s in self.g.saved.values() if s.standby], [model] * 4
                )
            second = list(pool.map(post, [("history?", sid) for sid in ids]))
            self.assertEqual([s for s, _, _ in second], ids)
            self.assertEqual(
                [t for _, _, t in second], [t + "\nhistory?" for t in tags]
            )
            with self.g.lock:
                self.assertEqual(
                    [self.g.saved[i].terminal.process.pid for i in ids], pids
                )
        self.assertEqual(self.calls.call_count, 8)
        report = self.g.overview(self.owner)["process_pool"]
        self.assertEqual((report["warm_chats"], report["standby_ready"]), (4, 4))

    def test_low_memory_refresh_discovers_models_once_without_retaining_spares(self):
        self.g.mode = "live"
        self.enterContext(patch.object(resident, "available_mib", return_value=396))
        self.g.enable_resident(self.owner)
        self.assertTrue(self.g.discovered_models)
        with patch.object(
            self.g, "_prepare_standby", wraps=self.g._prepare_standby
        ) as start:
            self.g.login.on_confirmed()
            self.g.refill.result(timeout=30)
            for _ in range(4):
                self.g.service_actions()
            self.assertEqual(start.call_count, 1)
        self.assertTrue(self.g.discovered_models)
        self.assertEqual(self.g.sessions(self.owner), [])
        self.calls.assert_not_called()

    def test_two_managed_chats_stay_warm_until_expiry_or_eviction(self):
        self.g.enable_resident(self.owner)
        self.wait_for_pool()
        options = {"model": "claude-opus-4-6", "system": "fixture", "tools": [TOOL]}
        with closing(
            HTTPConnection("127.0.0.1", self.g.server_port, timeout=30)
        ) as client:
            first, _, _ = self.request(client, "first", **options)
            second, _, _ = self.request(client, "second", **options)
            self.assertNotEqual(first, second)
            # Age both idle timers. One session has less than a full
            # idle window left so renewal must respect its own deadline.
            with self.g.lock:
                chats = (self.g.saved[first], self.g.saved[second])
                processes = {s.id: s.terminal.process for s in chats}
                chats[0].deadline = time.monotonic() + 60
                deadlines = {s.id: s.deadline for s in chats}
                for s in chats:
                    s.warm_until = time.monotonic() - 1
            self.assertNotEqual(processes[first].pid, processes[second].pid)
            self.g.service_actions()
            active = {s["id"]: s for s in self.g.sessions(self.owner)}
            for sid, name in ((first, "first"), (second, "second")):
                self.assertTrue(active[sid]["warm"], name)
                self.assertEqual(active[sid]["pid"], processes[sid].pid)
                with self.g.lock:
                    self.assertEqual(self.g.saved[sid].deadline, deadlines[sid])
                    self.assertLessEqual(self.g.saved[sid].warm_until, deadlines[sid])
                current, _, text = self.request(
                    client, "history?", identity=sid, **options
                )
                self.assertEqual((current, text), (sid, name + "\nhistory?"))
                with self.g.lock:
                    self.assertIs(self.g.saved[sid].terminal.process, processes[sid])

            third, _, _ = self.request(client, "third", **options)
            active = {s["id"]: s for s in self.g.sessions(self.owner)}
            self.assertFalse(active[first]["warm"])
            self.assertEqual(active[second]["pid"], processes[second].pid)
            self.assertTrue(active[third]["warm"])
            processes[first].wait(timeout=10)
            with self.g.lock:
                self.g.saved[second].deadline = time.monotonic() - 1
            self.g.service_actions()
            active = {s["id"]: s for s in self.g.sessions(self.owner)}
            self.assertNotIn(second, active)
            self.assertTrue(active[third]["warm"])
            processes[second].wait(timeout=10)
        self.assertEqual(self.calls.call_count, 5)
        self.assertEqual(self.g.meter.report(self.owner)["totals"]["reused"], 2)

    def test_confirmed_login_replaces_only_blank_workers_without_a_guest_restart(self):
        self.g.enable_resident(self.owner)
        pool = self.wait_for_pool()
        with closing(
            HTTPConnection("127.0.0.1", self.g.server_port, timeout=30)
        ) as client:
            first, _, text = self.request(client, "before")
            self.assertEqual(text, "echo: before")
            old = self.wait_for_pool()
            self.g.login.on_confirmed()
            new = self.wait_for_pool()
            self.assertTrue(set(old).isdisjoint(new))
            self.assertTrue(set(old.values()).isdisjoint(new.values()))
            self.assertEqual(self.calls.call_count, 1)
            second, _, text = self.request(client, "after", stream=True)
            self.assertIn(second, new)
            self.assertEqual(text, "echo: after")
            sid, _, text = self.request(client, "history?", identity=first)
            self.assertEqual((sid, text), (first, "before\nhistory?"))
        sessions = {s["id"]: s for s in self.g.sessions(self.owner)}
        self.assertEqual(sessions[first]["pid"], pool[first])
        self.assertEqual(self.calls.call_count, 3)

    def test_http_connection_resets_receipts_streaming_and_authentication(self):
        with closing(
            HTTPConnection("127.0.0.1", self.g.server_port, timeout=30)
        ) as client:
            first, a, _ = self.request(client, "one", stream=True)
            sock = client.sock
            self.assertIsNotNone(sock)
            client.request("GET", "/v1/models", headers={"X-Api-Key": KEY})
            with client.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertIsNone(response.getheader("X-Session-ID"))
                self.assertIsNone(response.getheader("X-Request-ID"))
                self.assertFalse(response.chunked)
                response.read()
            second, b, text = self.request(client, "different")
            self.assertNotEqual(first, second)
            self.assertNotEqual(a, b)
            self.assertEqual(text, "echo: different")
            self.assertIs(client.sock, sock)
            client.request("GET", "/v1/usage")
            with client.getresponse() as response:
                self.assertEqual(response.status, 401)
                self.assertTrue(response.will_close)
                self.assertIsNone(response.getheader("X-Request-ID"))
                response.read()
            self.assertIsNone(client.sock)
        self.assertEqual(self.calls.call_count, 2)

    def test_only_authenticated_relay_may_request_extended_idle_per_turn(self):
        with closing(
            HTTPConnection("127.0.0.1", self.g.server_port, timeout=5)
        ) as client:
            sock = None
            for value, expected in (
                ("120", "timeout=135"),
                ("30", None),
                (None, None),
                ("120", "timeout=135"),
            ):
                headers = {"X-Api-Key": KEY}
                if value:
                    headers["X-Orbit-Keepalive"] = value
                client.request("GET", "/v1/models", headers=headers)
                with client.getresponse() as r:
                    self.assertEqual(r.status, 200)
                    self.assertEqual(r.getheader("Keep-Alive"), expected)
                    self.assertIsNone(r.getheader("X-Orbit-History"))
                    r.read()
                self.assertIsNotNone(client.sock)
                if sock:
                    self.assertIs(client.sock, sock)
                sock = client.sock
            client.request("GET", "/v1/models", headers={"X-Orbit-Keepalive": "120"})
            with client.getresponse() as r:
                self.assertEqual(r.status, 401)
                self.assertIsNone(r.getheader("Keep-Alive"))
                self.assertTrue(r.will_close)
                r.read()
        self.calls.assert_not_called()

    def test_extended_kvm_idle_is_bounded_and_negotiated_once_per_request(self):
        with closing(
            HTTPConnection("127.0.0.1", self.g.server_port, timeout=5)
        ) as client:
            for base, offers, key, expected in (
                ("120", ("600",), KEY, "timeout=615"),
                ("120", (), KEY, "timeout=135"),
                ("120", ("601",), KEY, "timeout=135"),
                ("120", ("600", "600"), KEY, "timeout=135"),
                (None, ("600",), KEY, None),
                ("120", ("600",), KEY, "timeout=615"),
                ("120", ("600",), None, None),
            ):
                client.putrequest("GET", "/v1/models")
                if key:
                    client.putheader("X-Api-Key", key)
                if base:
                    client.putheader("X-Orbit-Keepalive", base)
                for value in offers:
                    client.putheader("X-Orbit-Relay-Idle", value)
                client.endheaders()
                with client.getresponse() as r:
                    self.assertEqual(r.status, 200 if key else 401)
                    self.assertEqual(r.getheader("Keep-Alive"), expected)
                    self.assertEqual(r.will_close, key is None)
                    r.read()
        self.calls.assert_not_called()

    def test_ambiguous_request_framing_always_closes_connection(self):
        for headers in [
            [("Content-Length", "1")],
            [("Content-Length", "0"), ("Content-Length", "0")],
            [("Transfer-Encoding", "chunked")],
            [("Content-Length", "+0")],
        ]:
            with closing(
                HTTPConnection("127.0.0.1", self.g.server_port, timeout=5)
            ) as client:
                client.putrequest("GET", "/v1/models")
                client.putheader("x-api-key", KEY)
                for name, value in headers:
                    client.putheader(name, value)
                client.endheaders()
                with client.getresponse() as response:
                    self.assertEqual(response.status, 400)
                    self.assertTrue(response.will_close)
                    response.read()
                self.assertIsNone(client.sock)
        self.calls.assert_not_called()

    def test_inline_system_kept_for_first_request_and_history(self):
        options = {
            "model": "sonnet",
            "max_tokens": 4096,
            "system": "base prompt",
            "output_config": {"effort": "medium"},
        }
        user = {"role": "user", "content": "hi"}
        marker = {
            "role": "system",
            "content": [
                {
                    "type": "text",
                    "text": "extra prompt",
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "output_config": {"effort": "medium"},
        }
        first = Request({**options, "messages": [user, marker]})
        marker["content"] = "extra prompt"
        followup = Request(
            {
                **options,
                "messages": [
                    user,
                    marker,
                    {"role": "assistant", "content": "answer"},
                    user,
                ],
            }
        )
        self.assertEqual(first.system, "base prompt\n\nextra prompt")
        self.assertEqual(first.profile, followup.profile)
        self.assertEqual(len(first.messages), 1)
        self.assertEqual(len(followup.messages), 3)
        for bad in (
            {"content": "x" * MAX_SYSTEM_BYTES},
            {"content": "x\0"},
            {"output_config": {"effort": "max"}},
            {"content": [{"type": "image"}]},
        ):
            with self.assertRaises(ValueError):
                Request({**options, "messages": [user, {**marker, **bad}]})

    def test_single_credential_required(self):
        for h in (
            {"Authorization": KEY},
            {"Authorization": "Bearer " + KEY, "x-api-key": KEY},
        ):
            with closing(
                HTTPConnection("127.0.0.1", self.g.server_port, timeout=5)
            ) as conn:
                conn.request("GET", "/v1/usage", headers=h)
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 401)
        self.calls.assert_not_called()

    def test_echo_does_not_print_cli_guidance(self):
        _, deltas, _ = mock_model._reply(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": "<system-reminder>private</system-reminder>hi",
                    }
                ]
            }
        )
        self.assertEqual("".join(d["text"] for d in deltas), "echo: hi")


class GuestTerminal(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "Linux guest transport")
    def test_modes_are_distinct(self):
        with patch.object(attach, "ADDRESS", b"\0test-slot-" + os.urandom(12)):
            for native in (True, False):
                with attach.share_local_access(KEY, 8787, native=native):
                    self.assertEqual(attach.current(), (None if native else KEY, 8787))
        with (
            self.assertRaises(ValueError),
            attach.share_local_access("not-a-slot-key", 8787),
        ):
            self.fail("Bad key accepted")

    def test_separate_screen_profiles(self):
        with (
            tempfile.TemporaryDirectory() as home,
            patch.dict(os.environ, {"HOME": home}),
        ):
            folder = attach.private_home(KEY)
            self.assertEqual(attach.private_home(KEY), folder)
            self.assertNotIn(KEY, str(folder))
            self.assertNotEqual(
                attach.private_home("slot-" + secrets.token_urlsafe(32)), folder
            )
            self.assertTrue(folder.is_relative_to(Path(home)))
            self.assertEqual(0o700, folder.stat().st_mode & 0o777)

    def test_native_cli_uses_guest_home_and_no_overrides(self):
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        with (
            tempfile.TemporaryDirectory() as home,
            patch.dict(
                os.environ,
                {
                    "HOME": home,
                    "ANTHROPIC_AUTH_TOKEN": "unused",
                    "CLAUDE_CONFIG_DIR": "/unused",
                    "ANTHROPIC_BASE_URL": "https://invalid.invalid",
                    "CLAUDE_CODE_OAUTH_TOKEN": "unused",
                    "SSH_AUTH_SOCK": "/unused",
                    "LD_PRELOAD": "unused",
                },
            ),
            patch.object(attach, "current", return_value=(None, 8787)),
            patch.object(
                attach.OfficialCLI, "open", return_value=open(os.devnull, "rb")
            ),
            patch.object(attach.os, "isatty", return_value=True),
            patch.object(attach.os, "chdir") as chdir,
            patch.object(attach.os, "execve", side_effect=SystemExit) as run,
            self.assertRaises(SystemExit),
        ):
            attach.main()
        chdir.assert_called_once_with(Path(home) / "workspace")
        executable, args, env = run.call_args.args
        self.assertIsInstance(executable, int)
        self.assertEqual(args, ["/home/slot/.local/bin/claude"])
        self.assertEqual(env["HOME"], home)
        self.assertEqual(
            set(env),
            {
                "HOME",
                "PATH",
                "LANG",
                "TERM",
                "COLORTERM",
                "DISABLE_AUTOUPDATER",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                "DISABLE_TELEMETRY",
                "DISABLE_ERROR_REPORTING",
                "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY",
                "DISABLE_FEEDBACK_COMMAND",
            },
        )


if __name__ == "__main__":
    unittest.main()
