"""An offline report never contains user messages, secrets or live session state."""

import json
import stat
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import offline
from fleet import Fleet
from slot.meter import UsageLedger

HISTORY = {
    "enabled": True,
    "total": 15,
    "archived": 10,
    "saved": 11,
    "interrupted": 2,
    "resumed": 23,
    "waiting_tool": 2,
    "errors": 1,
}


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temp) / "console"
        self.m = Fleet(self.root).add("local", "demo", start=False)
        self.ledger = UsageLedger()
        self.addCleanup(self.ledger.close)
        self.now = int(time.time() * 1000)
        self.ledger.record(
            owner="fixture",
            session="a" * 36,
            model="sonnet",
            route="/v1/messages",
            request_id="req_" + "b" * 32,
            status="ok",
            usage={
                "input_tokens": 2,
                "cache_read_input_tokens": 8,
                "cache_creation_input_tokens": 6,
                "output_tokens": 4,
            },
            first_ms=4.2,
            elapsed_ms=11.1,
            reused=True,
        )
        self.record = self.ledger.report("fixture", 200, since_ms=0)
        self.record.update(record_errors=0, snapshot_ms=self.now)
        self.record["recent"][0].update(
            prompt="secret-question", key=self.m.spec["key"]
        )
        self.record["sessions"] = [{"name": "secret-session"}]
        self.record["totals"]["body"] = "secret-answer"
        self.record["history"] = {
            **HISTORY,
            "name": "secret-name",
            "content": "secret-prompt",
            "tool_result": {"text": "secret-result"},
            "sessions": self.record["sessions"],
            "key": self.m.spec["key"],
        }

    def test_aggregate_and_request_allowlist(self):
        result = offline.clean(self.record)
        self.assertEqual(result["sessions"], [])
        self.assertEqual(result["history"], HISTORY)
        self.assertEqual(result["totals"]["requests"], 1)
        self.assertEqual(result["totals"]["total_tokens"], 20)
        self.assertEqual(result["totals"]["cache_hit_rate"], 0.5)
        self.assertTrue(result["recent"][0]["reused"])
        self.assertNotIn("secret-", json.dumps(result))
        self.assertNotIn(self.m.spec["key"], json.dumps(result))
        for field, value in (
            ("route", "secret"),
            ("session", self.m.spec["key"]),
            ("input_tokens", "secret"),
            ("elapsed_ms", float("nan")),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                offline.clean(
                    {
                        **self.record,
                        "recent": [{**self.record["recent"][0], field: value}],
                    }
                )

    def test_one_bounded_overview_request(self):
        with (
            patch("offline.HTTPConnection") as connection,
            patch("offline.midnight", return_value=100),
        ):
            conn = connection.return_value
            response = conn.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps(self.record).encode()
            saved = offline.capture(12345, "fixture")
            conn.request.assert_called_once_with(
                "GET",
                "/v1/overview?limit=200&since_ms=100",
                headers={"x-api-key": "fixture"},
            )
            response.read.assert_called_once_with(offline.MAX_REPORT_BYTES + 1)
            self.assertEqual(saved["history"], HISTORY)
            self.assertEqual(saved["sessions"], [])
            self.assertNotIn("secret-", json.dumps(saved))
            response.read.return_value = b" " * (offline.MAX_REPORT_BYTES + 1)
            with self.assertRaisesRegex(ValueError, "Oversized"):
                offline.capture(12345, "fixture")

    def test_shanghai_day_rolls_at_1600_utc_even_on_new_year(self):
        boundary = (
            int(datetime.fromisoformat("2027-01-01T00:00:00+08:00").timestamp()) * 1000
        )
        for offset, expected in [
            (-1, -86_400_000),
            (0, 0),
            (1, 0),
            (86_400_000, 86_400_000),
        ]:
            with self.subTest(offset=offset):
                self.assertEqual(
                    offline.midnight(boundary + offset), boundary + expected
                )
        for now, expected in [(boundary - 1, 1), (boundary, 0), (boundary + 1, 0)]:
            with (
                self.subTest(now=now),
                patch("offline.time.time", return_value=now / 1000),
            ):
                restored = offline.restore({**self.record, "snapshot_ms": boundary - 1})
                self.assertEqual(restored["today"]["requests"], expected)
                self.assertEqual(restored["totals"]["requests"], 1)
                self.assertEqual(len(restored["recent"]), 1)

    def test_capture_crossing_shanghai_midnight_keeps_the_requested_day(self):
        boundary = int(datetime.fromisoformat("2026-12-28T16:00:00+00:00").timestamp())
        with (
            patch("offline.HTTPConnection") as connection,
            patch("offline.time.time", return_value=boundary - 1) as clock,
        ):
            conn = connection.return_value
            response = conn.getresponse.return_value.__enter__.return_value
            response.status = 200

            def finish(_limit):
                clock.return_value = boundary + 1
                return json.dumps(self.record).encode()

            response.read.side_effect = finish
            saved = offline.capture(12345, "fixture")
            conn.request.assert_called_once_with(
                "GET",
                f"/v1/overview?limit=200&since_ms={(boundary - 86_400) * 1000}",
                headers={"x-api-key": "fixture"},
            )
            self.assertEqual(saved["snapshot_ms"], (boundary - 1) * 1000)
            self.assertEqual(offline.restore(saved)["today"]["requests"], 0)
            self.assertEqual(offline.restore(saved)["totals"]["requests"], 1)
            conn.request.reset_mock()
            new = offline.capture_response(conn, "fixture")
            self.assertEqual(offline.restore(new)["today"]["requests"], 1)
            conn.request.assert_called_once_with(
                "GET",
                f"/v1/overview?limit=200&since_ms={boundary * 1000}",
                headers={"x-api-key": "fixture"},
            )

    def test_old_disabled_and_invalid_history_keep_usage(self):
        old = self.record.copy()
        del old["history"]
        self.assertNotIn("history", offline.restore(old))
        disabled = dict.fromkeys(HISTORY, 0)
        disabled["enabled"] = False
        self.assertEqual(
            offline.restore({**old, "history": disabled})["history"], disabled
        )
        invalid = [None, [], "secret", {}, {**HISTORY, "enabled": 1}]
        for field in HISTORY.keys() - {"enabled"}:
            for value in (True, -1, 2**63, 1.0, "1", None, {"name": "secret"}):
                invalid.append({**HISTORY, field: value})
        invalid.append({**HISTORY, "interrupted": 2**63 - 1})
        for i, history in enumerate(invalid):
            with self.subTest(i=i):
                out = offline.restore({**old, "history": history})
                self.assertNotIn("history", out)
                self.assertEqual(out["totals"]["requests"], 1)

    def test_offline_waiters_are_interrupted_once(self):
        report = offline.restore(self.record)
        self.assertEqual(
            report["history"], {**HISTORY, "waiting_tool": 0, "interrupted": 4}
        )
        self.assertEqual(self.record["history"]["waiting_tool"], 2)
        self.assertEqual(offline.restore(report)["history"], report["history"])
        self.assertNotIn("secret-", json.dumps(report))

    def test_windows_keep_only_real_ledger_counts_and_model_groups(self):
        # The existing row predates reported_model. Nine named rows must keep
        # both the unknown bucket and the tail outside the top eight.
        for i in range(9):
            self.ledger.record(
                owner="fixture",
                session="a" * 36,
                model="sonnet",
                route="/v1/messages",
                request_id=f"req_{i:032x}",
                usage={
                    "input_tokens": i + 1,
                    "reported_model": f"claude-fixture-{i}[1m]",
                },
                first_ms=1,
                elapsed_ms=2,
                reused=False,
                status="ok",
            )
        windows = self.ledger.report(
            "fixture", 200, windows=True, reset_at=self.now / 1000 + 3600
        )["windows"]
        self.assertEqual(windows["week"]["basis"], "subscription")
        self.assertEqual(windows["month"]["basis"], "rolling_30d")
        self.assertEqual(windows["week"]["unknown_usage"], 9)
        self.assertEqual(
            [row["kind"] for row in windows["week"]["models"]],
            ["reported"] * 8 + ["unreported", "other"],
        )
        extra = {
            "windows": {
                **windows,
                "extra": "secret-ignored",
                "week": {
                    **windows["week"],
                    "user": "secret-user",
                    "models": [
                        {**row, "owner": "secret-owner", "key": self.m.spec["key"]}
                        for row in windows["week"]["models"]
                    ],
                },
            },
            "process_pool": {"private": "secret-pool"},
            "seats": {"occupied": 1},
            "dispatch": {"enabled": True},
        }
        saved = offline.clean({**self.record, **extra})
        self.assertEqual(saved["windows"], windows)
        self.assertTrue({"seats", "dispatch", "process_pool"}.isdisjoint(saved))
        self.assertNotIn("secret-", json.dumps(saved))
        self.assertNotIn(self.m.spec["key"], json.dumps(saved))
        with patch("offline.midnight", return_value=self.now + 1):
            restored = offline.restore(saved)
        self.assertEqual(restored["today"]["requests"], 0)
        self.assertEqual(restored["windows"], windows)
        self.assertEqual(restored["snapshot_ms"], self.now)

    def test_partial_window_compatibility_and_invalid_counts(self):
        self.assertNotIn("windows", offline.restore(self.record))
        windows = self.ledger.report("fixture", 0, windows=True)["windows"]
        self.assertEqual(windows["week"]["basis"], "rolling_7d")
        self.assertNotIn("models", windows["week"])
        self.assertEqual(
            offline.clean({**self.record, "windows": windows})["windows"], windows
        )
        for value in (None, [], {}, True, "secret-text"):
            self.assertNotIn(
                "windows", offline.clean({**self.record, "windows": value})
            )
        bad = [
            {"basis": "rolling_30d"},
            {"basis": {}},
            {"since_ms": 2**53},
            {"since_ms": False},
            {"requests": 0},
            {"unknown_usage": 2},
            {"total_tokens": 999},
        ]
        bad.extend(
            {key: value}
            for key in offline.WINDOW_COUNTS
            for value in (True, -1, 1.5, 2**53, "secret-value", None, [])
        )
        for change in bad:
            with self.subTest(change=change):
                raw = {**windows, "week": {**windows["week"], **change}}
                saved = offline.restore({**self.record, "windows": raw})
                self.assertEqual(saved["windows"], {"month": windows["month"]})
                self.assertEqual(saved["totals"]["requests"], 1)

    def test_bad_model_group_never_hides_valid_window_or_leaks_raw_data(self):
        window = self.ledger.report("fixture", 200, windows=True)["windows"]["week"]
        model = window["models"][0]
        summary = {k: v for k, v in window.items() if k != "models"}
        for models in (
            None,
            "secret-text",
            [],
            [None],
            [model] * 11,
            [{**model, "reported_model": "secret-field"}],
            [
                {
                    **model,
                    "kind": "reported",
                    "reported_model": "claude-id\nsecret-field",
                }
            ],
            [{**model, "kind": "reported", "reported_model": "claude-" + "a" * 97}],
            [{**model, "kind": "secret-kind"}],
            [{**model, "requests": 2}],
            [{**model, "unknown_usage": 1}],
            [{**model, "input_tokens": 3, "output_tokens": 3}],
        ):
            with self.subTest(models=models):
                saved = offline.clean(
                    {
                        **self.record,
                        "windows": {"week": {**summary, "models": models}},
                    }
                )
                self.assertEqual(saved["windows"], {"week": summary})
                self.assertNotIn("secret-", json.dumps(saved))
        named = [
            {**model, "kind": "reported", "reported_model": f"claude-{i}"}
            for i in range(9)
        ]
        for groups in (named, [model, model], [named[0], named[0]]):
            invalid = {
                **summary,
                **{key: len(groups) * model[key] for key in offline.WINDOW_COUNTS},
                "models": groups,
            }
            saved = offline.clean({**self.record, "windows": {"week": invalid}})
            self.assertNotIn("models", saved["windows"]["week"])

    def test_private_snapshot_on_stop_and_reload(self):
        self.m.state = "ready"
        self.m.since = self.now
        self.m.port = 12345
        self.m.process = Mock()
        self.m.process.poll.return_value = None
        with patch(
            "offline.capture", return_value=offline.clean(self.record)
        ) as capture:
            self.m.stop(poweroff=False)
            self.m.thread.join(timeout=5)
            capture.assert_called_once_with(self.m.port, self.m.spec["key"])
        self.assertEqual(self.m.state, "stopped")
        self.assertEqual(stat.S_IMODE(self.m.snapshot.stat().st_mode), 0o600)
        f = Fleet(self.root)
        report = f.select(self.m.spec["id"]).offline_usage()
        self.assertEqual(report["recent"][0]["total_tokens"], 20)
        self.assertEqual(report["history"]["interrupted"], 4)
        self.assertEqual(report["history"]["waiting_tool"], 0)
        text = self.m.snapshot.read_text()
        self.assertEqual(json.loads(text)["history"], HISTORY)
        self.assertNotIn(self.m.spec["key"], text)
        self.assertNotIn("secret-", text)
        self.assertIsNone(f.add("other", "demo", start=False).offline_usage())
        self.m.snapshot.chmod(0o644)
        self.assertIsNone(self.m.offline_usage())

    def test_new_day_keeps_totals_only(self):
        with patch("offline.midnight", return_value=self.now + 1):
            out = offline.restore(self.record)
        self.assertEqual(out["today"]["requests"], 0)
        self.assertIsNone(out["today"]["cache_hit_rate"])
        self.assertEqual(out["totals"]["requests"], 1)
        self.assertEqual(out["history"]["resumed"], HISTORY["resumed"])
        self.assertEqual(len(out["recent"]), 1)

    def test_guest_unavailable_does_not_prevent_shutdown(self):
        self.m.state = "ready"
        self.m.since = self.now
        self.m.port = 12345
        self.m.process = Mock()
        self.m.process.poll.return_value = None
        with patch("offline.capture", side_effect=TimeoutError):
            self.m.stop(poweroff=False)
            self.m.thread.join(timeout=5)
        self.assertEqual(self.m.state, "stopped")
        self.assertIsNone(self.m.offline_usage())


if __name__ == "__main__":
    unittest.main()
