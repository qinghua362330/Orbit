"""One policy fixture shared by real Rust serialization and the guest."""

import json
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import admission


def wire():
    sample = Path(__file__).parent / "fixtures" / "admission-v1.json"
    return json.dumps(json.loads(sample.read_text()), separators=(",", ":"))


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.policy = admission.parse([wire()])
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        self.server = SimpleNamespace(archive=SimpleNamespace(conn=self.db))
        self.snapshot = {
            "plan": {"status": "ok", "subscription_type": "pro"},
            "max_turns": 12,
            "quota": {"status": "empty", "stale": False},
        }
        self.tier = self.policy["tiers"]["pro"]
        self.clock = patch("admission.time.time", return_value=10000)
        self.time = self.clock.start()
        self.addCleanup(self.clock.stop)

    def ask(self, busy=0, *, continuing=False, delivery=False):
        return admission.admit(
            self.server,
            self.policy,
            self.snapshot,
            busy=busy,
            continuing=continuing,
            delivery=delivery,
        )

    def test_strict_wire_missing_duplicate_unknown_bad_ranges_and_overflow(self):
        self.assertIsNone(admission.parse([]))
        raw = wire()
        for values in (
            [raw, raw],
            [raw[:-1] + ',"v":1}'],
            [raw.replace('"v":1', '"v":true')],
            [raw.replace('"rpm":0', '"rpm":-1')],
            [raw.replace('"extra":0', '"extra":21')],
            [raw.replace('"grace":0.05', '"grace":NaN')],
            [raw.replace('"new":0.0', '"new":null')],
            [raw.replace('"default"', '"unknown"')],
            [raw.replace('"rpm":0', '"rpm":null')],
            [raw.replace('"v":1', '"v":1,"prompt":"no"')],
            ["[" * 2048],
            [" " * 3073],
            [raw + "\n"],
            ["null"],
        ):
            with self.assertRaises(ValueError):
                admission.parse(values)

    def test_new_sticky_resource_and_pending_checks_have_distinct_scopes(self):
        self.assertIsNone(self.ask(1))
        self.assertEqual(self.ask(2), admission._BUSY)
        self.assertIsNone(self.ask(2, continuing=True))
        self.assertEqual(self.ask(3, continuing=True), admission._BUSY)
        self.snapshot["max_turns"] = 1
        self.assertEqual(self.ask(1, continuing=True), admission._BUSY)
        self.assertIsNone(self.ask(10, delivery=True))
        self.policy = None
        self.assertIsNone(self.ask(1))

    def test_verified_max_multiplier_team_seat_and_unknown(self):
        plan = self.snapshot["plan"]
        plan.update(subscription_type="max", rate_limit_tier="default_claude_max_5x")
        self.assertIsNone(self.ask(5))
        self.assertEqual(self.ask(6), admission._BUSY)
        plan.update(rate_limit_tier="default_claude_max_20x")
        self.assertIsNone(self.ask(11))
        self.assertEqual(self.ask(12, continuing=True), admission._BUSY)
        self.snapshot["plan"] = {"status": "ok", "subscription_type": "team"}
        self.assertEqual(self.ask(3, continuing=True), admission._BUSY)
        self.snapshot["plan"]["seat_tier"] = "premium"
        self.assertIsNone(self.ask(4, continuing=True))
        self.snapshot["plan"] = {"status": "unknown"}
        self.assertEqual(self.ask(4), admission._BUSY)
        self.assertIsNone(self.ask(3))

    def test_live_usage_handles_grace_hard_gate_reset_and_stale_readings(self):
        sample = self.snapshot["quota"]
        sample.update(
            status="ok",
            checked_at_ms=9900000,
            five_hour={"used_percentage": 85, "resets_at": 10010},
            seven_day={"used_percentage": 70},
        )
        self.assertEqual(self.ask(), admission._NEW)
        self.assertIsNone(self.ask(continuing=True))
        sample["five_hour"]["used_percentage"] = 90
        self.assertEqual(self.ask(continuing=True), admission._QUOTA)
        self.assertIsNone(self.ask(delivery=True))
        self.time.return_value = 10010
        self.assertIsNone(self.ask())
        sample["seven_day"]["used_percentage"] = 85
        self.assertEqual(self.ask(), admission._QUOTA)
        sample["stale"] = True
        self.assertIsNone(self.ask())
        sample["stale"] = False
        self.time.return_value = 10200
        self.assertIsNone(self.ask())
        self.time.return_value = 9000
        self.assertIsNone(self.ask())

    def test_exhaustion_and_rpm_do_not_charge_denied_claims(self):
        self.snapshot["quota"].update(
            status="ok", checked_at_ms=9900000, seven_day={"used_percentage": 72}
        )
        self.policy.update(new=0.70, stop=0.75)
        self.tier.update(five=0.0, week=0.0, rpm=1)
        self.assertEqual(self.ask(), admission._NEW)
        self.snapshot["quota"]["seven_day"]["used_percentage"] = 79
        self.assertEqual(self.ask(continuing=True), admission._QUOTA)
        self.snapshot["quota"]["seven_day"]["used_percentage"] = 40
        with patch("admission.time.monotonic", return_value=1):
            self.assertIsNone(self.ask())
            self.assertEqual(self.ask(continuing=True), admission._RATE)
            self.assertIsNone(self.ask(delivery=True))
        with patch("admission.time.monotonic", return_value=61):
            self.assertIsNone(self.ask())

    def test_hourly_and_daily_survive_reopen_and_midnight_without_session_ids(self):
        self.tier.update(daily=2, hourly=1)
        self.assertIsNone(self.ask())
        self.assertEqual(self.ask(), admission._HOUR)
        self.assertIsNone(self.ask(continuing=True))
        self.time.return_value = 13600
        self.assertIsNone(self.ask())
        self.server = SimpleNamespace(archive=SimpleNamespace(conn=self.db))
        self.assertEqual(self.ask(), admission._DAY)
        self.policy["day"] += 1
        self.assertEqual(self.ask(), admission._HOUR)
        self.time.return_value = 17200
        self.assertIsNone(self.ask())
        self.assertEqual(
            self.db.execute("SELECT * FROM admission_windows").fetchall(),
            [(17200, 20001, 1)],
        )

    def test_disabled_daily_gate_never_opens_db_and_enabled_gate_fails_closed(self):
        self.server = SimpleNamespace()
        self.assertIsNone(self.ask())
        self.tier["daily"] = 1
        self.assertIn("unavailable", self.ask())
        self.assertIsNone(self.ask(continuing=True))
