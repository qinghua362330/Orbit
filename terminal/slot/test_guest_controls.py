"""Exercise the guest HTTP boundary with no network beyond loopback."""

import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

import gateway
import privacy
import quota
from runtime import Failure


def reading(percent=25, reset=2_000_000_000):
    return {
        "status": "ok",
        "five_hour": {"used_percentage": percent, "resets_at": reset},
        "seven_day": {"used_percentage": 64, "resets_at": None},
        "seven_day_sonnet": None,
        "seven_day_opus": None,
    }


class QuotaCacheTests(unittest.TestCase):
    def test_freshness_reset_cooldown_failure_and_logout(self):
        cache = quota.Cache()
        self.assertEqual(cache.read()["status"], "empty")
        fetch = MagicMock(
            side_effect=[
                reading(0, 1200),
                reading(5),
                {"status": "timeout"},
                {"status": "signed_out"},
            ]
        )
        with (
            patch("quota.time.time", return_value=1000) as now,
            patch("quota.time.monotonic", return_value=10) as tick,
        ):
            first = cache.refresh(fetch)
            self.assertEqual(first["checked_at_ms"], 1000000)
            self.assertFalse(first["stale"])
            self.assertEqual(first["five_hour"]["used_percentage"], 0)
            tick.return_value = 38
            self.assertEqual(cache.refresh(fetch), first)
            self.assertEqual(fetch.call_count, 1)
            now.return_value = 1201
            self.assertTrue(cache.read()["stale"])
            tick.return_value = 211
            second = cache.refresh(fetch)
            self.assertFalse(second["stale"])
            now.return_value = 1502
            self.assertTrue(cache.read()["stale"])
            tick.return_value = 512
            failed = cache.refresh(fetch)
            self.assertEqual(failed["status"], "timeout")
            self.assertTrue(failed["stale"])
            self.assertEqual(failed["checked_at_ms"], second["checked_at_ms"])
            self.assertEqual(failed["five_hour"], second["five_hour"])
            tick.return_value = 514
            self.assertEqual(cache.refresh(fetch), failed)
            tick.return_value = 525
            logged_out = cache.refresh(fetch)
            self.assertEqual(logged_out["status"], "signed_out")
            self.assertIsNone(logged_out["checked_at_ms"])
            self.assertIsNone(logged_out["five_hour"])

    def test_slow_probe_never_leaks_across_account_change(self):
        cache = quota.Cache()
        started, finish = threading.Event(), threading.Event()

        def fetch():
            started.set()
            finish.wait(3)
            return reading()

        worker = threading.Thread(target=cache.refresh, args=(fetch,))
        worker.start()
        try:
            self.assertTrue(started.wait(1))
            self.assertEqual(cache.read()["status"], "empty")
            self.assertEqual(
                cache.refresh(lambda: self.fail("second CLI"))["status"], "busy"
            )
            cache.clear()
        finally:
            finish.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(cache.read()["status"], "empty")


class GuestControls(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.srv = gateway.Gateway(["test-only"], None, 0, 30)
        self.addCleanup(self.srv.server_close)
        worker = threading.Thread(
            target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(lambda: self.assertTrue(worker.is_alive()))
        self.status = self.enterContext(
            patch.object(self.srv.login, "_cli_status", return_value={"loggedIn": True})
        )
        self.enterContext(
            patch.object(self.srv.login, "capability", return_value=(False, False))
        )
        self.probe = self.enterContext(
            patch.object(quota, "probe", return_value=reading())
        )

    def req(self, route, body=None, code=200, key="test-only", **headers):
        if key:
            headers["X-Api-Key"] = key
        data = (
            body
            if isinstance(body, bytes) or body is None
            else json.dumps(body).encode()
        )
        with closing(
            http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=3)
        ) as client:
            client.request(
                "GET" if data is None else "POST", "/v1/" + route, data, headers
            )
            with client.getresponse() as res:
                payload = json.loads(res.read())
                self.assertEqual(res.status, code, payload)
                self.assertIsNone(res.getheader("X-Session-ID"))
                return payload

    def test_capacity_requires_managed_mode_auth_and_no_selector(self):
        self.req("capacity", code=404)
        with patch.object(self.srv, "passive_quota", self.srv.quota):
            self.req("capacity", code=401, key=None)
            self.req("capacity?refresh=true", code=400)
            self.req("capacity", {}, 405)
            for field in (
                "X-Session-ID",
                "X-Conversation-ID",
                "X-Claude-Code-Session-ID",
                "X-VM2API-Pool",
            ):
                self.req("capacity", code=400, **{field: "no"})
            for mode in ("demo", "deepseek"):
                with patch.object(self.srv, "mode", mode):
                    self.req("capacity", code=404)
            value = self.req("capacity")
            self.assertEqual(
                value,
                {
                    "plan": {"status": "unknown"},
                    "quota": self.req("quota"),
                    "max_turns": 4,
                },
            )
        self.probe.assert_not_called()
        self.status.assert_not_called()

    def test_policy_persists_and_is_bound_to_its_revision(self):
        policy = self.req("telemetry")
        self.assertEqual(policy, privacy.default_policy())
        new = policy | {
            "disable_nonessential_traffic": False,
            "disable_feedback_survey": False,
        }
        self.assertEqual(self.req("telemetry", new), new | {"revision": 1})
        self.req("telemetry", policy, 409)
        self.assertEqual(self.req("telemetry"), new | {"revision": 1})
        self.assertEqual(privacy.read_policy(self.home), new | {"revision": 1})
        self.req("quota", {"refresh": True})
        env = self.probe.call_args.args[-1]
        self.assertEqual(env["DISABLE_TELEMETRY"], "1")
        self.assertNotIn("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", env)
        self.assertNotIn("CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY", env)

    def test_busy_settings_leave_history_and_process_untouched(self):
        policy = self.req("telemetry")
        s = MagicMock(
            standby=False,
            pending={"a": 1},
            cooling=None,
            deadline=float("inf"),
            warm_until=float("inf"),
        )
        s.terminal.process.poll.return_value = None
        self.srv.saved["fixture"] = s
        self.req("telemetry", policy, 409)
        self.srv.saved.clear()
        self.srv.running.add(s)
        self.req("telemetry", policy, 409)
        self.srv.running.clear()
        self.srv.login.current = object()
        try:
            self.req("telemetry", policy, 409)
            self.assertEqual(self.req("quota", {"refresh": True})["status"], "busy")
        finally:
            self.srv.login.current = None
        s.end_process.assert_not_called()
        s.pending = {}
        self.srv.saved["fixture"] = s
        updated = self.req("telemetry", policy)
        self.assertEqual(updated["revision"], 1)
        self.assertEqual(self.srv.saved["fixture"], s)
        s.cooling.result(timeout=3)
        s.end_process.assert_called_once()
        self.srv.saved.clear()

    def test_controls_are_native_only_and_reject_extra_fields_and_selectors(self):
        for path in ["telemetry", "quota"]:
            self.req(path, code=401, key=None)
            self.req(path, {}, 401, key="wrong")
            self.req(path + "?key=x", code=400)
            self.req(path + "?key=x", {}, 400)
            for name in [
                "X-Session-ID",
                "X-Conversation-ID",
                "X-Claude-Code-Session-ID",
            ]:
                self.req(path, code=400, **{name: "x"})
                self.req(path, {}, 400, **{name: "x"})
            for body in [
                b"{}",
                b"null",
                b"[]",
                b'{"a":1,"a":2}',
                b'{"refresh":true,"refresh":true}',
                {"refresh": 1},
                {"refresh": False},
                {"refresh": "true"},
                {"refresh": True, "slot": "other"},
                {"prompt": "do not infer"},
            ]:
                self.req(path, body, 400)
            self.req(path, b"x" * 4097, 413)
            for mode in ("demo", "deepseek"):
                with patch.object(self.srv, "mode", mode):
                    self.req(path, code=404)
                    self.req(path, {}, 404)
        policy = privacy.default_policy()
        self.req("telemetry", b'{"revision":0,' + json.dumps(policy).encode()[1:], 400)
        self.req("telemetry", policy | {"disable_telemetry": 1}, 400)
        self.status.assert_not_called()
        self.probe.assert_not_called()

    def test_quota_never_bills_a_turn_or_opens_a_conversation(self):
        self.assertEqual(self.req("quota")["status"], "empty")
        self.probe.assert_not_called()
        with (
            patch.object(self.srv, "claim", side_effect=AssertionError("no turn")),
            patch.object(self.srv, "record", side_effect=AssertionError("no bill")),
        ):
            self.status.return_value = {
                "loggedIn": True,
                "email": "private@example.invalid",
            }
            data = self.req("quota", {"refresh": True})
            self.assertNotIn("private", json.dumps(data))
            self.assertEqual(data["status"], "ok")
            self.assertEqual(self.req("quota"), data)
            self.assertEqual(self.req("quota", {"refresh": True}), data)
            self.assertEqual(self.probe.call_count, 1)
            self.assertFalse(self.srv.saved)
            self.assertFalse(self.srv.running)
            self.assertEqual(self.req("usage")["totals"]["requests"], 0)
            self.assertEqual(self.req("overview")["health_24h"], [[0, 0]] * 48)
            self.srv._refresh_signed_in_standby()
            self.assertEqual(self.req("quota")["status"], "empty")
            self.status.return_value = {"loggedIn": False}
            self.assertEqual(
                self.req("quota", {"refresh": True})["status"], "signed_out"
            )
            self.probe.assert_called_once()

    def test_owner_usage_windows_use_only_fresh_data_without_invoking_a_cli(self):
        owner = gateway.digest("test-only")
        self.srv.resident = owner
        self.srv.passive_quota = self.srv.quota
        self.assertEqual(self.srv.usage_windows("other"), {})
        self.assertIsNone(self.req("usage")["five_hour"])
        profile = self.home / ".claude" / ".credentials.json"
        profile.parent.mkdir(exist_ok=True)
        profile.touch()
        reset = int(time.time()) + 600
        sample = reading(0)
        sample["five_hour"]["resets_at"] = reset
        sample["seven_day"] = {"used_percentage": 10.25, "resets_at": reset}
        self.srv.quota.refresh(lambda: sample)
        with patch.object(Path, "open", side_effect=AssertionError("no reads")):
            report = self.req("usage?limit=0")
            self.assertEqual(report["platform"], "anthropic")
            self.assertEqual(report["unit"], "percent_used")
            self.assertEqual(report["source"], "claude-code")
            self.assertEqual(
                report["five_hour"],
                {"utilization": 0, "status": None, "resets_at": reset},
            )
            self.assertEqual(report["seven_day"]["utilization"], 10.25)
            self.assertNotIn("seven_day_opus", report)
            self.assertNotIn("five_hour", self.req("usage?since_ms=1"))
            self.assertEqual(report["recent"], [])
            with patch.object(quota.time, "time", return_value=time.time() + 305):
                self.assertIsNone(self.req("usage")["seven_day"])
            self.srv.login._review = True
            try:
                self.assertIsNone(self.req("usage")["five_hour"])
            finally:
                self.srv.login._review = False
        replacement = profile.with_suffix(".new")
        replacement.touch()
        replacement.replace(profile)
        self.assertIsNone(self.req("usage")["seven_day"])
        self.status.assert_not_called()
        self.probe.assert_not_called()

    def test_manual_terminal_switch_invalidates_read_only_views_before_next_probe(self):
        profile = self.home / ".claude" / ".credentials.json"
        profile.parent.mkdir(exist_ok=True)
        profile.touch()
        self.probe.side_effect = [reading(91), reading(9)]
        self.assertEqual(
            self.req("quota", {"refresh": True})["five_hour"]["used_percentage"], 91
        )
        replacement = profile.with_suffix(".new")
        replacement.touch()
        replacement.replace(profile)
        with patch.object(Path, "open", side_effect=AssertionError("no reads")):
            self.assertEqual(self.req("quota")["status"], "empty")
            self.assertIsNone(self.req("quota")["five_hour"])
        self.probe.assert_called_once()
        self.status.assert_called_once()
        self.assertEqual(
            self.req("quota", {"refresh": True})["five_hour"]["used_percentage"], 9
        )
        profile.unlink()
        self.assertIsNone(self.req("quota")["five_hour"])
        self.assertEqual(self.probe.call_count, 2)

    def test_switch_or_metadata_failure_during_probe_discards_result(self):
        profile = self.home / ".claude" / ".credentials.json"
        profile.parent.mkdir(exist_ok=True)

        def switch(*_):
            profile.touch()
            return reading(91)

        self.probe.side_effect = switch
        self.assertIsNone(self.req("quota", {"refresh": True})["five_hour"])
        self.probe.side_effect = None
        self.assertEqual(self.req("quota", {"refresh": True})["status"], "ok")
        with patch.object(Path, "lstat", side_effect=PermissionError):
            self.assertEqual(self.req("quota")["status"], "unavailable")
        self.assertIsNone(self.req("quota")["five_hour"])

    def test_manual_switch_during_cooldown_never_reuses_the_previous_account(self):
        self.status.return_value = {"loggedIn": True, "email": "one@example.invalid"}
        self.probe.side_effect = [reading(91), reading(9), reading(0)]
        self.assertEqual(
            self.req("quota", {"refresh": True})["five_hour"]["used_percentage"], 91
        )
        self.status.return_value = {"loggedIn": True, "email": "two@example.invalid"}
        self.assertEqual(
            self.req("quota", {"refresh": True})["five_hour"]["used_percentage"], 9
        )
        self.assertEqual(self.req("quota")["five_hour"]["used_percentage"], 9)
        self.assertEqual(self.probe.call_count, 2)
        # A switch observed by the login UI between refreshes invalidates
        # snapshots without another get_usage request.
        self.status.return_value = {"loggedIn": True, "email": "three@example.invalid"}
        with patch("browserlogin.STATUS_TTL", 0):
            self.assertEqual(self.req("login")["email"], "three@example.invalid")
        self.assertIsNone(self.req("quota")["five_hour"])
        self.assertEqual(self.probe.call_count, 2)
        self.assertEqual(
            self.req("quota", {"refresh": True})["five_hour"]["used_percentage"], 0
        )
        self.status.return_value = None
        self.assertEqual(self.req("quota", {"refresh": True})["status"], "unavailable")
        self.assertIsNone(self.req("quota")["five_hour"])

    def test_switch_cools_idle_processes_without_interrupting_tool_calls(self):
        idle, waiting = [
            MagicMock(
                standby=False,
                pending=pending,
                cooling=None,
                deadline=float("inf"),
                warm_until=float("inf"),
                login_epoch=0,
            )
            for pending in ({}, {"call": 1})
        ]
        with self.srv.lock:
            self.srv.saved.update(idle=idle, waiting=waiting)
        try:
            self.srv.login.on_confirmed()
            idle.cooling.result(timeout=3)
            idle.end_process.assert_called_once()
            waiting.end_process.assert_not_called()
            self.assertEqual(idle.login_epoch, self.srv.login_epoch)
            self.assertNotEqual(waiting.login_epoch, self.srv.login_epoch)
            with self.srv.lock:
                waiting.pending = {}
                self.srv._cool_idle(waiting)
            waiting.cooling.result(timeout=3)
            waiting.end_process.assert_called_once()
        finally:
            with self.srv.lock:
                self.srv.saved.clear()

    def test_malformed_egress_cannot_fall_back_to_a_direct_connection(self):
        with patch.object(
            self.srv.login, "_proxy", side_effect=Failure(503, "synthetic-secret")
        ):
            data = self.req("quota", {"refresh": True})
        self.assertEqual(data["status"], "unavailable")
        self.assertNotIn("synthetic-secret", json.dumps(data))
        self.probe.assert_not_called()
