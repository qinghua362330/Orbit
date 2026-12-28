"""Fake status reports, synthetic profiles and in-memory HTTP only."""

import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import gateway
import quota

TIER = "default_claude_max_20x"
MAX = {"status": "ok", "subscription_type": "max"}
PRO = {"status": "ok", "subscription_type": "pro"}
UNAVAILABLE = {"status": "unavailable"}
OFFICIAL = {
    "loggedIn": True,
    "authMethod": "claude.ai",
    "apiProvider": "firstParty",
    "subscriptionType": "max",
}
REPORT = {
    **OFFICIAL,
    "email": "fake@example.invalid",
    "orgId": "dummy-org",
    "orgName": "dummy-name",
}


def response(data, code=0):
    if not isinstance(data, bytes):
        data = json.dumps(data).encode()
    return subprocess.CompletedProcess([], code, data, b"private diagnostic")


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.home / ".claude"
        self.source = self.folder / ".credentials.json"
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.enterContext(
            patch.object(ThreadingHTTPServer, "__init__", return_value=None)
        )
        self.enterContext(patch.object(ThreadingHTTPServer, "server_close"))
        self.official = MagicMock()
        self.server = gateway.Gateway(
            ["fake-local"], None, 0, 30, official=self.official
        )
        self.addCleanup(self.server.server_close)
        self.login = self.server.login
        self.run = self.enterContext(
            patch("browserlogin.subprocess.run", return_value=response(REPORT))
        )
        for target in (
            "quota.probe",
            "gateway.Gateway.claim",
            "gateway.Gateway.record",
        ):
            self.enterContext(
                patch(target, side_effect=AssertionError("not a plan command"))
            )

    def write(self, data):
        self.folder.mkdir(mode=0o700, exist_ok=True)
        tmp = self.folder / "synthetic"
        tmp.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
        tmp.chmod(0o600)
        tmp.replace(self.source)

    def lookup(self):
        return self.server.admin_request("/v1/subscription")

    def test_official_status_without_multiplier_only_supplements_confirmed_max(self):
        for tier in ("default_claude_max_5x", "default_claude_max_20x", None):
            self.write(
                {"claudeAiOauth": {"subscriptionType": "max", "rateLimitTier": tier}}
            )
            self.run.return_value = response(OFFICIAL)
            expected = MAX | ({"rate_limit_tier": tier} if tier is not None else {})
            self.assertEqual(self.lookup(), expected)
        for plan in ("pro", "team", "enterprise"):
            self.write({"claudeAiOauth": {"subscriptionType": plan}})
            self.run.return_value = response(OFFICIAL | {"subscriptionType": plan})
            with patch(
                "quota._local_plan", side_effect=AssertionError("unneeded read")
            ):
                self.assertEqual(
                    self.lookup(), {"status": "ok", "subscription_type": plan}
                )
        self.assertEqual(self.login.status(), {"loggedIn": True})

    def test_first_signed_out_command_may_create_an_empty_configuration_directory(self):
        signed_out = {
            "loggedIn": False,
            "authMethod": "none",
            "apiProvider": "firstParty",
        }

        def initial(*args, **kwargs):
            self.folder.mkdir(mode=0o700, exist_ok=True)
            (self.home / ".claude.json").write_text("{}")
            return response(signed_out, 1)

        self.run.side_effect = initial
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.lookup(), {"status": "signed_out"})
        self.assertEqual(self.lookup(), {"status": "signed_out"})
        self.assertEqual(self.run.call_count, 1)
        self.assertEqual(self.login.status(), {"loggedIn": False})
        self.write(
            {"claudeAiOauth": {"subscriptionType": "max", "rateLimitTier": TIER}}
        )
        self.run.side_effect = None
        self.run.return_value = response(OFFICIAL)
        self.assertEqual(self.lookup(), MAX | {"rate_limit_tier": TIER})

    def test_only_verified_status_is_run_and_old_login_fields_are_unchanged(self):
        self.run.return_value = response(
            REPORT | {"rateLimitTier": TIER, "seatTier": "premium"}
        )
        with patch("quota._local_plan", side_effect=AssertionError("no fallback")):
            self.assertEqual(self.lookup(), MAX | {"rate_limit_tier": TIER})
        self.assertEqual(self.run.call_args.args[0][1:], ["auth", "status", "--json"])
        child = self.run.call_args.kwargs
        self.assertEqual(child["stdin"], subprocess.DEVNULL)
        self.assertEqual(child["stderr"], subprocess.DEVNULL)
        self.assertEqual(child["env"]["HOME"], str(self.home))
        self.assertEqual(child["env"]["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
        self.assertEqual(child["env"]["DISABLE_TELEMETRY"], "1")
        self.official.open.assert_called_once()
        self.assertEqual(
            self.login.status(), {"loggedIn": True, "email": REPORT["email"]}
        )
        self.assertNotIn("dummy", repr(self.login._plan))
        self.assertNotIn("fake@", repr(self.login._plan))

    def test_boundaries_for_known_unknown_team_and_third_party_reports(self):
        for change, result in [
            ({"subscriptionType": "pro", "rateLimitTier": TIER}, PRO),
            (
                {"subscriptionType": "free"},
                {"status": "ok", "subscription_type": "free"},
            ),
            (
                {"subscriptionType": "enterprise"},
                {"status": "ok", "subscription_type": "enterprise"},
            ),
            (
                {"subscriptionType": "team", "seatTier": "standard"},
                {"status": "ok", "subscription_type": "team", "seat_tier": "standard"},
            ),
            (
                {"subscriptionType": "team", "seatTier": "premium"},
                {"status": "ok", "subscription_type": "team", "seat_tier": "premium"},
            ),
            (
                {
                    "subscriptionType": "team",
                    "seatTier": "other",
                    "rateLimitTier": TIER,
                },
                {"status": "ok", "subscription_type": "team"},
            ),
            (
                {"rateLimitTier": "default_claude_max_5x"},
                MAX | {"rate_limit_tier": "default_claude_max_5x"},
            ),
            ({"rateLimitTier": "invalid"}, MAX),
            ({"subscriptionType": None, "rateLimitTier": TIER}, {"status": "unknown"}),
            ({"subscriptionType": "max_20x"}, {"status": "unknown"}),
            ({"subscriptionType": []}, {"status": "unknown"}),
            ({"authMethod": "api_key"}, {"status": "unsupported"}),
            ({"authMethod": "oauth"}, {"status": "unsupported"}),
            ({"apiProvider": "bedrock"}, {"status": "unsupported"}),
            ({"apiKeySource": "user"}, {"status": "unsupported"}),
            ({"loggedIn": False}, {"status": "signed_out"}),
            ({"loggedIn": 1}, UNAVAILABLE),
        ]:
            with self.subTest(change=change):
                self.assertEqual(
                    quota.subscription(REPORT | change, self.home, (None,)), result
                )

    def test_metadata_is_optional_and_never_a_login_or_tier_guess(self):
        self.assertEqual(self.lookup(), MAX)
        self.write(
            {
                "claudeAiOauth": {
                    "subscriptionType": "max",
                    "rateLimitTier": TIER,
                    "accessToken": "not-real",
                }
            }
        )
        self.assertEqual(self.lookup(), MAX | {"rate_limit_tier": TIER})
        self.assertNotIn("not-real", repr(self.login._plan))
        self.run.return_value = response(REPORT | {"subscriptionType": None})
        self.write({"claudeAiOauth": {"subscriptionType": "pro"}})
        self.assertEqual(self.lookup(), PRO)
        self.write({"claudeAiOauth": {"rateLimitTier": TIER}})
        self.assertEqual(self.lookup(), {"status": "unknown"})
        for report, expected in [
            (REPORT | {"loggedIn": False}, {"status": "signed_out"}),
            (REPORT | {"authMethod": "api_key"}, {"status": "unsupported"}),
            (REPORT | {"apiProvider": "vertex"}, {"status": "unsupported"}),
            (REPORT | {"subscriptionType": "pro"}, PRO),
        ]:
            self.run.return_value = response(report)
            self.write(
                {"claudeAiOauth": {"subscriptionType": "max", "rateLimitTier": TIER}}
            )
            with patch(
                "quota._local_plan", side_effect=AssertionError("no local read")
            ):
                self.assertEqual(self.lookup(), expected)

    def test_conflicting_accounts_plans_and_ambiguous_json_fail_closed(self):
        for conflict in (
            {"orgUuid": "different"},
            {"email": "different@example.invalid"},
            {"orgId": []},
        ):
            self.write(
                {
                    "claudeAiOauth": {
                        "subscriptionType": "max",
                        "rateLimitTier": TIER,
                        **conflict,
                    }
                }
            )
            self.assertEqual(self.lookup(), UNAVAILABLE)
        self.write(
            {"claudeAiOauth": {"subscriptionType": "pro", "rateLimitTier": TIER}}
        )
        self.assertEqual(self.lookup(), {"status": "unknown"})
        for bad in [
            b'{"claudeAiOauth":{"subscriptionType":"max","subscriptionType":"pro"}}',
            b'{"claudeAiOauth":{},"claudeAiOauth":{}}',
            b'{"claudeAiOauth":1}',
            b'{"claudeAiOauth":{"rateLimitTier":NaN}}',
            b"malformed private text",
        ]:
            self.write(bad)
            self.assertEqual(self.lookup(), UNAVAILABLE)

    def test_invalid_status_never_falls_through_to_local_data(self):
        with patch("quota._local_plan", side_effect=AssertionError("unverified")):
            for result in [
                response(REPORT, 1),
                response({}, 2),
                response(b'{"loggedIn":false,"loggedIn":true}'),
                response(b" " * 65537 + b'{"loggedIn":true}'),
                response({"loggedIn": "true"}),
                response(b"\xff"),
            ]:
                self.write({"claudeAiOauth": {"subscriptionType": "pro"}})
                self.run.return_value = result
                self.assertEqual(self.lookup(), UNAVAILABLE)
            self.write({"claudeAiOauth": {"subscriptionType": "pro"}})
            self.run.side_effect = subprocess.TimeoutExpired("private argument", 1)
            self.assertEqual(self.lookup(), UNAVAILABLE)

    def test_unsafe_sources_are_rejected_before_the_cli_can_follow_them(self):
        self.write({"claudeAiOauth": {"subscriptionType": "max"}})
        self.source.chmod(0o644)
        self.assertEqual(self.lookup(), UNAVAILABLE)
        self.source.chmod(0o600)
        os.link(self.source, self.folder / "copy")
        self.assertEqual(self.lookup(), UNAVAILABLE)
        self.write(b"x" * (quota._PROFILE_LIMIT + 1))
        self.assertEqual(self.lookup(), UNAVAILABLE)
        self.source.rename(self.folder / "large")
        os.mkfifo(self.source, mode=0o600)
        self.assertEqual(self.lookup(), UNAVAILABLE)
        self.source.rename(self.folder / "pipe")
        self.source.symlink_to(self.folder / "copy")
        self.assertEqual(self.lookup(), UNAVAILABLE)
        moved = self.folder.rename(self.home / "other")
        self.folder.symlink_to(moved)
        self.assertEqual(self.lookup(), UNAVAILABLE)
        self.run.assert_not_called()

    def test_short_failure_cooldown_expiry_and_no_mutable_result_alias(self):
        with patch("browserlogin.time.monotonic", return_value=100) as tick:
            first = self.lookup()
            first["email"] = "injected"
            tick.return_value = 159
            self.assertEqual(self.lookup(), MAX)
            self.assertEqual(self.run.call_count, 1)
            tick.return_value = 160
            self.run.return_value = response({}, 2)
            self.assertEqual(self.lookup(), UNAVAILABLE)
            tick.return_value = 169
            self.run.return_value = response(REPORT | {"subscriptionType": "pro"})
            self.assertEqual(self.lookup(), UNAVAILABLE)
            tick.return_value = 170
            self.assertEqual(self.lookup(), PRO)
            self.assertEqual(self.run.call_count, 3)

    def test_simultaneous_lookups_share_one_cli_without_blocking_login_readiness(self):
        started, release = threading.Event(), threading.Event()

        def slow(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(3))
            return response(REPORT)

        self.run.side_effect = slow
        with ThreadPoolExecutor(max_workers=9) as pool:
            jobs = [pool.submit(self.lookup) for _ in range(8)]
            try:
                self.assertTrue(started.wait(1))
                pool.submit(self.login.check_ready).result(timeout=1)
            finally:
                release.set()
            self.assertEqual([job.result() for job in jobs], [MAX] * len(jobs))
        self.assertEqual(self.run.call_count, 1)

    def test_manual_account_replacement_and_login_changes_do_not_publish_stale_data(
        self,
    ):
        self.write({"claudeAiOauth": {"subscriptionType": "max"}})
        self.assertEqual(self.lookup(), MAX)
        self.write({"claudeAiOauth": {"subscriptionType": "pro"}})
        self.run.return_value = response(REPORT | {"subscriptionType": "pro"})
        self.assertEqual(self.lookup(), PRO)
        self.assertEqual(self.run.call_count, 2)
        self.write({"claudeAiOauth": {"subscriptionType": "max"}})

        def replace(*args, **kwargs):
            self.write({})
            return response(REPORT)

        def close(*args, **kwargs):
            self.login.close()
            return response(REPORT)

        self.run.side_effect = replace
        self.assertEqual(self.lookup(), {"status": "busy"})
        self.run.side_effect = close
        self.assertEqual(self.lookup(), {"status": "busy"})
        self.run.side_effect = None
        self.run.return_value = response({"loggedIn": False}, 1)
        self.assertEqual(self.lookup(), {"status": "signed_out"})
        self.login.current = object()
        try:
            self.assertEqual(self.lookup(), {"status": "busy"})
        finally:
            self.login.current = None
        self.login._review = True
        self.assertEqual(self.lookup(), UNAVAILABLE)

    def test_unrelated_cli_settings_writes_do_not_invalidate_the_plan(self):
        config = self.home / ".claude.json"
        self.write(
            {"claudeAiOauth": {"subscriptionType": "max", "rateLimitTier": TIER}}
        )

        def touch(*args, **kwargs):
            config.write_text('{"synthetic":true}')
            (self.folder / "non-profile").write_text("unrelated")
            return response(REPORT)

        self.run.side_effect = touch
        self.assertEqual(self.lookup(), MAX | {"rate_limit_tier": TIER})
        config.write_text("{}")
        self.assertEqual(self.lookup(), MAX | {"rate_limit_tier": TIER})
        self.assertEqual(self.run.call_count, 1)

    def test_fresh_login_observations_revoke_previous_account_even_without_a_file(self):
        self.assertEqual(self.lookup(), MAX)
        self.run.return_value = response({"loggedIn": False}, 1)
        self.assertFalse(self.login.status(fresh=True)["loggedIn"])
        self.assertEqual(self.lookup(), {"status": "signed_out"})
        self.run.return_value = response(REPORT)
        self.assertTrue(self.login.status(fresh=True)["loggedIn"])
        self.assertEqual(self.lookup(), MAX)
        self.run.return_value = response(
            REPORT | {"email": "new@example.invalid", "subscriptionType": "pro"}
        )
        self.login.status(fresh=True)
        self.assertEqual(self.lookup(), PRO)
        self.assertNotIn("new@example.invalid", repr(self.login._plan))

    def http(self, *, method="GET", key="fake-local", suffix="", extra=""):
        headers = "" if key is None else f"x-api-key: {key}\r\n"
        body = "{}" if method == "POST" else ""
        raw = (
            f"{method} /v1/subscription{suffix} HTTP/1.1\r\n"
            f"Host: localhost\r\nConnection: close\r\nContent-Length: {len(body)}\r\n"
            f"{headers}{extra}\r\n{body}"
        )
        stream = MagicMock()
        stream.makefile.return_value = io.BytesIO(raw.encode())
        output = bytearray()
        stream.sendall.side_effect = output.extend
        gateway.Handler(stream, ("127.0.0.1", 1), self.server)
        head, data = bytes(output).split(b"\r\n\r\n", 1)
        self.assertNotIn(b"X-Session-ID", head)
        self.assertNotIn(b"X-Request-ID", head)
        self.assertIn(b"Cache-Control: no-store", head)
        return int(head.split()[1]), json.loads(data)

    def test_read_only_control_rejects_missing_keys_queries_and_selectors(self):
        for key in (None, "other"):
            self.assertEqual(self.http(key=key)[0], 401)
        for suffix in ("?", "?test", "?refresh=true"):
            self.assertEqual(self.http(suffix=suffix)[0], 400)
        for name in ("X-Session-ID", "X-Conversation-ID", "X-Claude-Code-Session-ID"):
            self.assertEqual(self.http(extra=name + ": fake\r\n")[0], 400)
        for mode in ("deepseek", "demo"):
            with patch.object(self.server, "mode", mode):
                self.assertEqual(self.http()[0], 404)
        self.assertEqual(self.http(method="POST")[0], 405)
        with patch.object(self.login, "official", None):
            self.assertEqual(self.http(), (200, {"status": "unsupported"}))
        self.run.assert_not_called()
        self.assertEqual(self.http(), (200, MAX))
