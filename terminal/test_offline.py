"""An offline report never contains user messages, secrets or live session state."""

import json
import stat
import tempfile
import time
import unittest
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
        with patch("offline.HTTPConnection") as connection, patch(
            "offline.midnight", return_value=100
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
