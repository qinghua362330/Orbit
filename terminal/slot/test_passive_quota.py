"""Synthetic Claude Code stdout only. No CLI, upstream, browser or real HOME."""

import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import gateway
import quota
import resident
from runtime import Failure, Slot
from test_quota import Cli, reply


SESSION = "05aaab49-4887-41e5-920b-8884f28a71c1"
NOW = 1_800_000_000
RESET = NOW + 1_000
INIT = {
    "type": "system",
    "subtype": "init",
    "session_id": SESSION,
    "apiKeySource": "none",
}
SCHEDULED = b'{"refresh":true,"scheduled":true}'
SIGNED_IN = {
    "loggedIn": True,
    "authMethod": "claude.ai",
    "apiProvider": "firstParty",
}


def written_at(when):
    return (
        datetime.fromtimestamp(when, timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def frame(name="five_hour", **changes):
    window = {"status": "allowed_warning", "resetsAt": RESET, "utilization": 0.86}
    return {
        "type": "rate_limit_event",
        "session_id": SESSION,
        "written_at": written_at(time.time()),
        "rate_limit_info": {
            "status": "allowed_warning",
            "rateLimitType": "five_hour",
            "resetsAt": RESET,
            "overageStatus": "rejected",
            "isUsingOverage": False,
            "unifiedWindows": {name: window | changes},
        },
    }


def line(obj):
    return json.dumps(obj).encode()


def active(five=20, week=35):
    report = quota._empty("ok")
    report["five_hour"] = {"used_percentage": five, "resets_at": RESET}
    report["seven_day"] = {"used_percentage": week, "resets_at": RESET + 3600}
    return report


class SyntheticProfile(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.profile = self.home / ".claude" / ".credentials.json"
        self.profile.parent.mkdir(mode=0o700)
        self.replace_profile()
        self.now = self.enterContext(patch("quota.time.time", return_value=NOW))
        self.clock = self.enterContext(patch("quota.time.monotonic", return_value=10))
        for target in ("subprocess.run", "subprocess.Popen"):
            self.enterContext(patch(target, side_effect=AssertionError("no probe")))
        self.enterContext(
            patch.object(ThreadingHTTPServer, "__init__", return_value=None)
        )
        self.enterContext(patch.object(ThreadingHTTPServer, "server_close"))

    def replace_profile(self):
        new = self.profile.with_suffix(".fake")
        new.write_bytes(b"synthetic, metadata only")
        new.chmod(0o600)
        new.replace(self.profile)

    def server(self, base=None, **options):
        srv = gateway.Gateway(["fake-local"], base, 0, 30, **options)
        self.addCleanup(srv.server_close)
        return srv


class PassiveQuotaTests(SyntheticProfile):
    def setUp(self):
        super().setUp()
        self.cache = quota.Cache(self.home)
        self.enterContext(patch("quota.probe", side_effect=AssertionError("no probe")))

    def stream(self, init=INIT):
        observer = self.cache.passive(self.home, SESSION)
        self.assertIsNotNone(observer)
        if init:
            observer(line(init), self.clock.return_value)
        return observer

    def test_partial_observation_preserves_contract_and_does_not_throttle_post(self):
        observer = self.stream()
        observer(line(frame(private="private synthetic")), 10)
        self.assertEqual(
            self.cache.read(),
            {
                **quota._empty("ok"),
                "five_hour": {"used_percentage": 86, "resets_at": RESET},
                "stale": False,
                "checked_at_ms": NOW * 1000,
            },
        )
        self.clock.return_value = 11
        self.assertEqual(self.cache.refresh(active)["seven_day"], active()["seven_day"])
        self.cache.refresh(lambda: self.fail("active cooldown was lost"))

    def test_no_guess_from_status_threshold_missing_number_or_bad_window(self):
        observer = self.stream()
        invalid = [None, False, True, -0.3, "0.75", 1.1, 80, float("nan"), float("inf")]
        for value in invalid:
            observer(line(frame(utilization=value)), 10)
        for value in ["five-hour", "overage", "unknown", "seven_day_oi"]:
            observer(line(frame(name=value)), 10)
        for value in [None, True, {}, [], {"five_hour": "unknown"}]:
            event = frame()
            event["rate_limit_info"]["unifiedWindows"] = value
            observer(line(event), 10)
        for value in [None, False, NOW, NOW - 1, 2.2, str(RESET), RESET * 1000]:
            observer(line(frame(resetsAt=value)), 10)
        for status in ("allowed", "allowed_warning", "rejected"):
            event = frame(status=status, surpassedThreshold=0.9)
            info = event["rate_limit_info"]
            info["utilization"] = 0.92
            del info["unifiedWindows"]["five_hour"]["utilization"]
            observer(line(event), 10)
        self.assertEqual(self.cache.read()["status"], "empty")

    def test_measured_unified_windows_ignore_the_outer_decision_and_overage(self):
        event = frame(status="allowed", utilization=0.23)
        info = event["rate_limit_info"]
        info["status"] = "allowed"
        windows = info["unifiedWindows"]
        windows["seven_day"] = {
            "status": "allowed",
            "utilization": 0.47,
            "resetsAt": RESET + 86400,
        }
        windows["overage"] = {"utilization": 1, "resetsAt": RESET}
        self.stream()(line(event), 10)
        result = self.cache.read()
        self.assertEqual(
            result["five_hour"], {"used_percentage": 23, "resets_at": RESET}
        )
        self.assertEqual(
            result["seven_day"], {"used_percentage": 47, "resets_at": RESET + 86400}
        )
        self.assertNotIn("overage", result)
        self.stream()(line(frame(utilization=0.92)), 11)
        self.assertEqual(self.cache.read()["five_hour"]["used_percentage"], 92)

    def test_buffered_frame_uses_cli_time_and_cannot_renew_or_rewind_windows(self):
        observer = self.stream()
        old = frame() | {"written_at": written_at(NOW - 299.5)}
        observer(line(old), 10)
        self.assertEqual(self.cache.read()["checked_at_ms"], NOW * 1000 - 299500)
        self.now.return_value += 1
        observer(line(old), 11)
        self.assertTrue(self.cache.read()["stale"])
        observer(line(frame()), 12)
        expected = self.cache.read()
        self.assertFalse(expected["stale"])
        for stamp in (None, NOW, "bad", written_at(NOW), written_at(NOW + 60)):
            observer(line(frame(utilization=0.99) | {"written_at": stamp}), 13)
            self.assertEqual(self.cache.read(), expected)

    def test_only_explicit_current_session_subscription_frames_are_accepted(self):
        for init in (
            None,
            INIT | {"apiKeySource": "user"},
            INIT | {"apiKeySource": "ANTHROPIC_API_KEY"},
            INIT | {"apiProvider": "bedrock"},
            INIT | {"session_id": "foreign"},
            INIT | {"parent_tool_use_id": "nested"},
        ):
            self.stream(init)(line(frame()), 10)
            self.assertEqual(self.cache.read()["status"], "empty")
        observer = self.stream()
        for name, value in zip(quota.WINDOWS, (0, 0.32, 0.56, 1)):
            observer(line(frame(name=name, utilization=value)), 10)
        report = self.cache.read()
        for key, pct in zip(quota.WINDOWS, (0, 32, 56, 100)):
            self.assertAlmostEqual(report[key]["used_percentage"], pct)
            self.assertEqual(report[key]["resets_at"], RESET)

    def test_injected_nested_or_wrong_session_data_cannot_write_quota(self):
        observer = self.stream()
        for event in (
            {"type": "assistant", "message": frame()},
            {"type": "stream_event", "event": frame()},
            {"type": "user", "tool_result": frame()},
            frame() | {"parent_tool_use_id": "tool"},
            frame() | {"session_id": "different"},
            frame() | {"rate_limit_info": []},
            frame() | {"rate_limit_info": None},
        ):
            observer(line(event), 10)
        observer(
            line(frame()).replace(
                b'"utilization":', b'"utilization": 0.25, "utilization":'
            ),
            10,
        )
        self.assertEqual(self.cache.read()["status"], "empty")

    def test_unmanaged_fixtures_and_alternate_providers_do_not_install_observer(self):
        for base, options, allowed in (
            (None, {"expected_proxy": None, "official": Mock()}, True),
            (None, {"official": Mock()}, False),
            (None, {"expected_proxy": None}, False),
            ("http://127.0.0.1:1", {"expected_proxy": None, "official": Mock()}, False),
            (
                None,
                {
                    "expected_proxy": None,
                    "official": Mock(),
                    "deepseek_key": "fake-test-only",
                },
                False,
            ),
        ):
            srv = self.server(base, **options)
            self.assertIs(srv.passive_quota, srv.quota if allowed else None)

    def test_unsafe_home_missing_or_replaced_credentials_disable_observation(self):
        other = self.home / "other"
        self.assertIsNone(self.cache.passive(other, SESSION))
        self.profile.chmod(0o644)
        self.assertIsNone(self.cache.passive(self.home, SESSION))
        old = self.profile.rename(self.profile.with_suffix(".old"))
        self.assertIsNone(self.cache.passive(self.home, SESSION))
        old.chmod(0o600)
        self.profile.symlink_to(old)
        self.assertIsNone(self.cache.passive(self.home, SESSION))

    def test_cli_pipe_keeps_existing_stream_events_and_excludes_rate_limits(self):
        event = {"type": "message_stop"}
        rows = [
            INIT,
            frame(),
            {"type": "stream_event", "event": event, "session_id": SESSION},
            {"type": "result", "session_id": SESSION},
        ]
        read_fd, write_fd = os.pipe()
        with os.fdopen(write_fd, "wb") as writer:
            writer.writelines(line(row) + b"\n" for row in rows)
        with os.fdopen(read_fd, "rb") as reader:
            slot = SimpleNamespace(
                deadline=40,
                waiting_result=None,
                discard_cli=False,
                config_request=None,
                warming=False,
                reused=False,
                started=10,
                mark=Mock(),
                id=SESSION,
            )
            proc = SimpleNamespace(stdout=reader)
            with closing(Slot.read_cli(slot, proc, self.stream(None))) as events:
                self.assertEqual(next(events), event)
                self.assertEqual(next(events), {"type": "cli_end"})
        self.assertEqual(self.cache.read()["five_hour"]["used_percentage"], 86)

    def test_no_cross_profile_writes_after_manual_rotation_or_management_clear(self):
        observer = self.stream()
        observer(line(frame()), 10)
        self.assertEqual(self.cache.read()["status"], "ok")
        self.replace_profile()
        observer(line(frame()), 11)
        self.assertEqual(self.cache.read()["status"], "empty")
        replacement = self.stream()
        self.cache.clear()
        replacement(line(frame()), 12)
        self.assertEqual(self.cache.read()["status"], "empty")

    def test_sign_out_drops_prior_windows_and_revokes_existing_process(self):
        observer = self.stream()
        observer(line(frame()), 10)
        self.assertEqual(self.cache.read()["status"], "ok")
        self.cache.refresh(lambda: quota._empty("signed_out"))
        observer(line(frame()), 12)
        report = self.cache.read()
        self.assertEqual(report["status"], "signed_out")
        self.assertIsNone(report["checked_at_ms"])
        self.assertIsNone(report["five_hour"])

    def test_home_directory_replacement_does_not_resurrect_old_observations(self):
        observer = self.stream()
        observer(line(frame()), 10)
        old = self.profile.parent.rename(self.home / "old")
        self.profile.parent.symlink_to(old)
        observer(line(frame()), 11)
        self.assertIsNone(self.cache.read()["five_hour"])

    def test_old_window_is_not_refreshed_by_unrelated_event(self):
        self.cache.refresh(active)
        self.now.return_value += 270
        self.clock.return_value += 270
        observer = self.stream()
        observer(line(frame()), self.clock.return_value)
        report = self.cache.read()
        self.assertEqual(report["checked_at_ms"], NOW * 1000)
        self.assertEqual(report["seven_day"], active()["seven_day"])
        self.assertEqual(report["five_hour"]["used_percentage"], 86)
        self.now.return_value += 30
        report = self.cache.read()
        self.assertIsNone(report["seven_day"])
        self.assertEqual(report["checked_at_ms"], (NOW + 270) * 1000)
        self.assertFalse(report["stale"])
        self.now.return_value += 270
        self.assertTrue(self.cache.read()["stale"])

    def test_reordered_events_reset_and_older_conversation_do_not_rewind_cache(self):
        a, b = self.stream(), self.stream()
        b(line(frame(resetsAt=NOW + 30)), 11)
        a(line(frame(utilization=0.95, resetsAt=NOW + 30)), 10)
        a(line(frame(utilization=0.6, resetsAt=NOW + 30)), 12)
        self.assertEqual(self.cache.read()["five_hour"]["used_percentage"], 86)
        self.now.return_value += 31
        self.assertTrue(self.cache.read()["stale"])
        b(line(frame(utilization=0)), 44)
        a(line(frame(resetsAt=NOW + 30)), 45)
        self.assertEqual(self.cache.read()["five_hour"]["used_percentage"], 0)

    def test_slow_active_read_cannot_overwrite_a_newer_observation(self):
        observer = self.stream()
        started, release = threading.Event(), threading.Event()

        def fetch():
            started.set()
            release.wait(3)
            return active()

        worker = threading.Thread(target=self.cache.refresh, args=(fetch,))
        worker.start()
        try:
            self.assertTrue(started.wait(1))
            observer(line(frame()), 11)
            self.assertEqual(self.cache.read()["five_hour"]["used_percentage"], 86)
        finally:
            release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        report = self.cache.read()
        self.assertEqual(report["five_hour"]["used_percentage"], 86)
        self.assertEqual(report["seven_day"], active()["seven_day"])

    def test_active_read_prevents_delayed_older_process_from_overwriting_it(self):
        observer = self.stream()
        self.clock.return_value += 2
        expected = self.cache.refresh(active)
        observer(line(frame()), 11)
        self.assertEqual(self.cache.read(), expected)


class ScheduledQuotaTests(SyntheticProfile):
    def setUp(self):
        super().setUp()
        self.srv = self.server(expected_proxy=None, official=Mock())
        self.auth = self.enterContext(
            patch.object(self.srv.login, "_status_report", return_value=SIGNED_IN)
        )
        self.probe = self.enterContext(patch("quota.Terminal", side_effect=self.cli))
        self.after_init = None

    def cli(self, *args, **kwargs):
        self.term = Cli(*args, **kwargs)

        def respond(item):
            if item["request"]["subtype"] == "initialize":
                if self.after_init:
                    self.after_init()
                return reply(item, {})
            self.assertEqual(
                item["request"], {"subtype": "get_usage", "skip_behaviors": True}
            )
            return reply(
                item,
                {
                    "rate_limits_available": True,
                    "rate_limits": {"five_hour": {"utilization": 18}},
                },
            )

        self.term.respond = respond
        return self.term

    def fetch(self, body=SCHEDULED):
        return self.srv.admin_request("/v1/quota", body)

    def capacity(self):
        return self.srv.admin_request("/v1/capacity")

    def test_capacity_is_read_only_and_plan_ttl_cannot_be_extended_by_reads(self):
        self.srv.pool = resident.ResidentPool()
        self.srv.pool.resources = 12
        self.srv.pool.check_memory(8000)
        empty = self.capacity()
        self.assertEqual(empty["max_turns"], 4)
        self.assertEqual(empty["plan"], {"status": "unknown"})
        self.auth.assert_not_called()
        self.auth.return_value = SIGNED_IN | {
            "subscriptionType": "max",
            "rateLimitTier": "default_claude_max_20x",
            "email": "not-visible@example.invalid",
            "unrelated": "not-visible",
        }
        plan = self.srv.admin_request("/v1/subscription")
        self.assertEqual(plan["rate_limit_tier"], "default_claude_max_20x")
        self.auth.assert_called_once()
        windows = self.srv.quota.refresh(active)
        with (
            patch(
                "quota.subscription_version",
                side_effect=AssertionError("no profile inspection"),
            ),
            patch.object(Path, "lstat", side_effect=AssertionError("no profile stat")),
            patch("os.open", side_effect=AssertionError("no I/O")),
            patch.object(
                self.srv.login, "subscription", side_effect=AssertionError("no CLI")
            ),
        ):
            for when in (10, 75, 309):
                self.clock.return_value = when
                current = self.capacity()
                self.assertEqual(
                    current, {"plan": plan, "quota": windows, "max_turns": 12}
                )
                self.assertNotIn("not-visible", json.dumps(current))
                current["plan"].clear()
                current["quota"]["five_hour"] = None
            self.clock.return_value = 310
            self.assertEqual(
                self.capacity(),
                {"plan": {"status": "unknown"}, "quota": windows, "max_turns": 4},
            )
        self.auth.assert_called_once()
        self.probe.assert_not_called()

    def test_capacity_falls_back_on_login_change_and_does_not_block_for_login(self):
        self.auth.return_value = SIGNED_IN | {"subscriptionType": "pro"}
        self.srv.admin_request("/v1/subscription")
        self.srv.quota.refresh(active)
        self.assertEqual(self.capacity()["plan"]["subscription_type"], "pro")
        with patch.object(self.srv.login, "current", object()):
            sample = self.capacity()
            self.assertEqual(sample["plan"], {"status": "busy"})
            self.assertIsNone(sample["quota"]["five_hour"])
        with self.srv.login.lock:
            result = []
            reader = threading.Thread(target=lambda: result.append(self.capacity()))
            reader.start()
            reader.join(1)
            self.assertFalse(reader.is_alive())
            self.assertEqual(result[0]["plan"], {"status": "busy"})
        with self.srv.quota._lock:
            self.assertEqual(self.capacity()["plan"], {"status": "busy"})
        self.replace_profile()
        self.assertEqual(self.fetch(None)["status"], "empty")
        self.assertEqual(self.capacity()["plan"], {"status": "unknown"})
        self.srv.admin_request("/v1/subscription")
        self.srv.quota.refresh(active)
        self.srv.login._plan_epoch += 1
        self.assertEqual(self.capacity()["plan"], {"status": "unknown"})
        self.assertIsNone(self.capacity()["quota"]["five_hour"])
        self.auth.return_value = {"loggedIn": False}
        self.assertEqual(self.fetch()["status"], "signed_out")
        self.assertEqual(self.capacity()["plan"], {"status": "signed_out"})

    def test_capacity_reuses_existing_authorized_status_without_credential_read(self):
        self.auth.return_value = SIGNED_IN | {
            "subscriptionType": "max",
            "rateLimitTier": "default_claude_max_5x",
        }
        with patch(
            "quota._local_plan", side_effect=AssertionError("no credential read")
        ):
            self.fetch()
            self.assertEqual(
                self.capacity()["plan"]["rate_limit_tier"], "default_claude_max_5x"
            )
            self.auth.return_value = SIGNED_IN | {"subscriptionType": "max"}
            self.clock.return_value = 210
            self.fetch()
            self.assertEqual(
                self.capacity()["plan"]["rate_limit_tier"], "default_claude_max_5x"
            )
            self.clock.return_value = 310
            self.assertEqual(self.capacity()["plan"], {"status": "unknown"})
            self.fetch()
            self.assertEqual(
                self.capacity()["plan"], {"status": "ok", "subscription_type": "max"}
            )
            self.assertLessEqual(self.capacity()["max_turns"], 4)
        self.assertEqual(self.auth.call_count, 3)
        self.assertEqual(self.probe.call_count, 3)

    def test_schedule_is_a_strict_managed_control_and_uses_one_login_check(self):
        for body in (
            b'{"refresh":true,"scheduled":1}',
            b'{"refresh":true,"scheduled":false}',
            b'{"refresh":true,"scheduled":true,"slot":"other"}',
            b'{"scheduled":true}',
            b'{"refresh":1,"scheduled":true}',
            b'{"refresh":true,"scheduled":true,"scheduled":true}',
        ):
            with self.assertRaises(Failure) as error:
                self.fetch(body)
            self.assertEqual(error.exception.code, 400)
        with self.assertRaises(Failure):
            self.server(official=Mock()).admin_request("/v1/quota", SCHEDULED)
        self.assertEqual(self.fetch(None)["status"], "empty")
        self.auth.assert_not_called()
        result = self.fetch()
        self.assertEqual(result["five_hour"]["used_percentage"], 18)
        self.assertEqual(self.fetch(None), result)
        self.auth.assert_called_once_with(None, subscription=True)
        self.probe.assert_called_once()
        self.assertEqual(len(self.term.requests), 2)

    def test_busy_turn_tool_or_login_skips_background_only(self):
        slot = Mock(standby=False, pending={})
        self.srv.running.add(slot)
        self.assertEqual(self.fetch()["status"], "busy")
        self.srv.running.clear()
        slot.pending = {"tool": 1}
        self.srv.saved["fake"] = slot
        self.assertEqual(self.fetch()["status"], "busy")
        self.srv.saved.clear()
        with patch.object(self.srv.login, "current", object()):
            self.assertEqual(self.fetch()["status"], "busy")
        self.probe.assert_not_called()
        self.auth.assert_not_called()
        self.srv.running.add(slot)
        self.assertEqual(self.fetch(b'{"refresh":true}')["status"], "ok")
        self.probe.assert_called_once()

    def test_recheck_after_login_and_before_sending_get_usage(self):
        def start_turn(*args, **kwargs):
            self.assertTrue(self.srv.lock.acquire(blocking=False))
            try:
                self.srv.running.add(Mock(standby=False, pending={}))
            finally:
                self.srv.lock.release()
            return SIGNED_IN

        self.auth.side_effect = start_turn
        self.assertEqual(self.fetch()["status"], "busy")
        self.probe.assert_not_called()
        self.srv.running.clear()
        self.auth.side_effect = None
        self.after_init = start_turn
        self.assertEqual(self.fetch()["status"], "busy")
        self.assertEqual(len(self.term.requests), 1)
        self.assertTrue(self.term.closed)
        self.assertEqual(self.fetch(None)["status"], "empty")

    def test_only_current_first_party_login_can_start_scheduled_get_usage(self):
        for report, expected in (
            (None, "unavailable"),
            ({"loggedIn": False}, "signed_out"),
            (SIGNED_IN | {"apiKeySource": "user"}, "unsupported"),
            (SIGNED_IN | {"authMethod": "apiKey"}, "unsupported"),
            (SIGNED_IN | {"apiProvider": "thirdParty"}, "unsupported"),
        ):
            self.srv.quota.clear()
            self.srv.quota.refresh(active)
            self.auth.return_value = report
            current = self.fetch()
            self.assertEqual(current["status"], expected)
            self.assertIsNone(current["five_hour"])
        self.auth.side_effect = lambda *a, **kw: self.replace_profile() or SIGNED_IN
        self.assertEqual(self.fetch()["status"], "busy")
        self.probe.assert_not_called()

    def test_profile_replaced_after_initialization_never_sends_get_usage(self):
        self.after_init = self.replace_profile
        self.assertNotEqual(self.fetch()["status"], "ok")
        self.assertEqual(len(self.term.requests), 1)
        self.assertEqual(self.fetch(None)["status"], "empty")

    def test_subscription_logout_also_clears_the_guest_read_cache(self):
        self.assertEqual(self.fetch()["status"], "ok")
        self.auth.return_value = {"loggedIn": False}
        plan = self.srv.admin_request("/v1/subscription")
        self.assertEqual(plan, {"status": "signed_out"})
        self.assertIsNone(self.fetch(None)["five_hour"])
        self.probe.assert_called_once()
