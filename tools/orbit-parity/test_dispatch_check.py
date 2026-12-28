"""Keep the dispatch comparison strict without confusing delayed writes with lost ones."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_check as check  # noqa: E402


def fixture():
    return {
        "mode": "shared",
        "rows": [
            dict(
                id=i,
                ingress_id=i,
                lease_id=i,
                stream=i % 2 == 0,
                wire=2,
                token=5,
                upstream_eof=6,
                end=8,
                wins=1,
            )
            for i in range(84)
        ],
        "releases": [[84, 0, 0]],
        "drain": 31000,
        "holds": 1,
        "missing": [1, 13, 13],
        "billing": {
            "key": dict(
                id="test",
                requests=114,
                quota_requests_used=114,
                tokens_in=1140,
                tokens_out=342,
                quota_used=0.00665,
            ),
            "usage": dict(
                api_key_id="test",
                total_logs=114,
                ok_logs=114,
                sum_tokens_in=1140,
                sum_tokens_out=342,
                sum_cost=0.006650000000000008,
            ),
        },
    }


def report(data):
    return check.summarize(
        "shared", f"DISPATCH {json.dumps(data)}\ntest result: ok. 1 passed; 0 failed;"
    )


class DispatchTests(unittest.TestCase):
    def test_early_snapshot_is_distinct_from_final_totals(self):
        summary = report(fixture())
        self.assertEqual(summary["settled"]["usage_rows"], 114)
        self.assertEqual(summary["at_last_response"]["missing"], [1, 13, 13])

    def test_incomplete_or_corrupt_results_fail(self):
        for key, value in [
            ("requests", 113),
            ("quota_requests_used", 115),
            ("tokens_in", 1130),
            ("tokens_out", 330),
            ("quota_used", 0),
        ]:
            data = fixture()
            data["billing"]["key"][key] = value
            with self.subTest(key=key), self.assertRaises(AssertionError):
                report(data)
        for key, value in [
            ("ok_logs", 113),
            ("total_logs", 115),
            ("api_key_id", "other"),
            ("sum_cost", 0.006),
        ]:
            data = fixture()
            data["billing"]["usage"][key] = value
            with self.subTest(key=key), self.assertRaises(AssertionError):
                report(data)
        for key, value in [
            ("id", 1),
            ("ingress_id", 1),
            ("lease_id", 1),
            ("wire", 9),
            ("token", 0),
            ("wins", 2),
        ]:
            data = fixture()
            data["rows"][0][key] = value
            with self.subTest(key=key), self.assertRaises(AssertionError):
                report(data)
        for key, value in [
            ("missing", [0, -1, 0]),
            ("holds", 115),
            ("releases", [[85, 0, 0]]),
            ("rows", []),
        ]:
            data = fixture()
            data[key] = value
            with self.subTest(key=key), self.assertRaises(AssertionError):
                report(data)

    def test_external_interfaces_fail_before_accessing_stores(self):
        with (
            patch.object(check.sys, "platform", "linux"),
            patch.object(
                check.socket, "if_nameindex", return_value=[(1, "lo"), (2, "eth0")]
            ),
            patch.object(check.subprocess, "check_output") as command,
        ):
            with self.assertRaisesRegex(SystemExit, "loopback"):
                check.test_environment()
            command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
