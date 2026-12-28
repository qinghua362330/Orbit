"""A settling window must not hide HTTP or field regressions."""

from email.message import Message
import hashlib
import json
from pathlib import Path
import sys
from threading import Event
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import http_matrix as matrix  # noqa: E402


def fixture(path, pending=False):
    return {
        "status": 200,
        "body": "dict",
        "structure_sha256": "empty" if pending else "filled",
        "_types": [
            name.rsplit(":", 1)[0] + ":NoneType" if pending else name
            for name in matrix.STAGES[path]
        ],
    }


class StageTests(unittest.TestCase):
    def test_only_nullable_fields_can_wait(self):
        for path in matrix.STAGES:
            self.assertEqual(matrix.phase(path, fixture(path)), [])
            self.assertTrue(matrix.phase(path, fixture(path, True)))
            for extra in ({"status": 401}, {"body": "list"}, {"_types": []}):
                with self.assertRaises(AssertionError):
                    matrix.phase(path, {**fixture(path), **extra})

    def test_stays_pending_if_one_member_is_still_null(self):
        path = "/api/panel/users"
        row = fixture(path)
        row["_types"].extend(fixture(path, True)["_types"])
        self.assertEqual(matrix.phase(path, row), ["/data/items[]/last_login_at"])

    def test_keep_both_snapshots_on_the_same_gateway(self):
        samples = {"admin GET " + path: fixture(path, True) for path in matrix.STAGES}
        with (
            patch.object(matrix, "admin", return_value="fresh") as login,
            patch.object(
                matrix, "panel", side_effect=lambda port, path, *, token: fixture(path)
            ),
            patch("builtins.print"),
        ):
            token, stages = matrix.settle_panel(1, "initial", "dummy", samples)
        self.assertEqual(token, "fresh")
        login.assert_called_once_with(1, password="dummy")
        for path in matrix.STAGES:
            self.assertEqual(stages[path]["initial_sha256"], "empty")
            self.assertTrue(stages[path]["initial_pending"])
            self.assertEqual(stages[path]["settled_sha256"], "filled")
            self.assertEqual(samples["admin GET " + path], fixture(path))

    def test_background_failure_does_not_turn_into_a_pass(self):
        samples = {"admin GET " + path: fixture(path, True) for path in matrix.STAGES}
        with (
            patch.object(matrix, "admin", return_value="fresh"),
            patch.object(
                matrix,
                "panel",
                side_effect=lambda port, path, *, token: fixture(path, True),
            ),
            patch.object(matrix, "monotonic", side_effect=[0, 106]),
            self.assertRaisesRegex(AssertionError, "Timed out waiting"),
        ):
            matrix.settle_panel(1, "initial", "dummy", samples)


class BackupTests(unittest.TestCase):
    @staticmethod
    def reply(status, payload):
        res = MagicMock(status=status, headers=Message())
        res.__enter__.return_value = res
        binary = isinstance(payload, bytes)
        res.headers["Content-Type"] = (
            "application/gzip" if binary else "application/json"
        )
        res.read.side_effect = [
            payload if binary else json.dumps(payload).encode(),
            b"",
        ]
        return res

    def exercise(self, received):
        source = b"\x1f\x8babc"
        item = {
            "id": "test-local",
            "file_exists": True,
            "status": "ok",
            "kind": "manual",
            "db_bytes": 3,
            "includes": {"db": True},
            "size_bytes": len(source),
            "sha256": hashlib.sha256(source).hexdigest(),
        }
        scheduled = {**item, "kind": "scheduled", "id": "fixture-auto"}
        with (
            patch.object(matrix, "HTTPConnection") as connection,
            patch("builtins.print"),
        ):
            connection.return_value.getresponse.side_effect = [
                self.reply(200, {"items": [scheduled], "config": {"enabled": True}}),
                self.reply(200, source),
                self.reply(201, {"item": item}),
                self.reply(
                    200, {"items": [item, scheduled], "config": {"enabled": False}}
                ),
                self.reply(200, received),
            ]
            result = {}
            ref = matrix.scheduled_backup(1, "temporary", result)
            matrix.backup_checks(1, "temporary", result, ref)
        return result

    def test_truncated_and_same_size_corrupt_download_both_fail(self):
        for payload in (b"\x1f\x8bab", b"\x1f\x8bbbc"):
            with self.assertRaises(AssertionError):
                self.exercise(payload)

    def test_exposes_only_verdict_not_temporary_values(self):
        report = self.exercise(b"\x1f\x8babc")
        self.assertTrue(
            report["check GET /api/panel/backups/:id/download"][
                "size_and_hash_verified"
            ]
        )
        self.assertNotIn("test-local", json.dumps(report))
        self.assertNotIn("fixture-auto", json.dumps(report))
        self.assertTrue(
            report["check GET /api/panel/backups/:id/download scheduled"][
                "size_and_hash_verified"
            ]
        )
        self.assertNotIn("temporary", json.dumps(report))

    def test_unexpected_scheduled_records_must_fail(self):
        for items in (
            [],
            [{"kind": "scheduled", "status": "failed"}],
            [{"kind": "manual", "status": "ok"}],
            [{}, {}],
        ):
            with (
                patch.object(matrix, "HTTPConnection") as connection,
                patch.object(matrix, "monotonic", side_effect=[0, 76]),
                self.assertRaises(AssertionError),
            ):
                connection.return_value.getresponse.return_value = self.reply(
                    200, {"items": items, "config": {"enabled": True}}
                )
                matrix.scheduled_backup(1, "dummy", {})

    def test_bad_backup_id_cannot_change_download_path(self):
        for ref in ("..", "./download", "x?query", "x#fragment", "%2e", ""):
            with self.assertRaises(AssertionError):
                matrix.backup_item(
                    dict(
                        id=ref,
                        kind="scheduled",
                        status="ok",
                        db_bytes=1,
                        includes={"db": True},
                    ),
                    "scheduled",
                )

    def test_no_other_diagnostic_post(self):
        with self.assertRaises(ValueError):
            matrix.panel(
                1, "/api/panel/proxies/refresh-helpers", token="dummy", check=True
            )


class PricingTests(unittest.TestCase):
    def test_only_expected_mock_outage_is_accepted(self):
        def snapshot(state, error=None, models=0):
            return json.dumps(
                {
                    "data": {
                        "models_dev": {
                            "status": state,
                            "models": models,
                            "error": error,
                            "fetched_at": None,
                        }
                    }
                }
            )

        self.assertEqual(matrix.price_boot_state(snapshot("never")), "never")
        self.assertEqual(
            matrix.price_boot_state(snapshot("error", matrix.PRICE_ERROR)), "error"
        )
        for case in (
            snapshot("error", "unexpected error"),
            snapshot("error", matrix.PRICE_ERROR, models=1),
            snapshot("ok"),
            snapshot("never", matrix.PRICE_ERROR),
        ):
            with self.assertRaises(AssertionError):
                matrix.price_boot_state(case)

    def recover(self, retained, count):
        def reply(active, sync):
            snapshot = {
                "status": "ok" if active else "error",
                "fetched_at": "first" if active else retained,
                "error": None if active else matrix.PRICE_ERROR,
                "models": 1 if active else count,
            }
            if sync:
                snapshot["ok"] = active
            return BackupTests.reply(
                200,
                {
                    "ok": True,
                    "data": {
                        "models_dev": snapshot,
                        "models": [
                            {
                                "id": matrix.TEST_MODEL,
                                "context": 8192,
                                "models_dev": {"input": 1.25, "output": 2.5},
                            }
                        ],
                    },
                },
            )

        results = {}
        responses = [
            reply(active, sync) for active in (True, False) for sync in (True, False)
        ]
        with patch.object(matrix, "HTTPConnection") as client, patch("builtins.print"):
            client.return_value.getresponse.side_effect = responses
            matrix.price_recovery(1, "dummy", Event(), results)
        return results

    def test_require_same_snapshot_after_recovery(self):
        for stamp, count in ((None, 1), ("second", 1), ("first", 0)):
            with self.assertRaises(AssertionError):
                self.recover(stamp, count)
        rows = self.recover("first", 1)
        self.assertEqual(len(rows), 4)
        self.assertEqual(
            [r["catalog"] for r in rows.values()], ["ok", "ok", "error", "error"]
        )
        self.assertNotIn("first", json.dumps(rows))


class BillingTests(unittest.TestCase):
    def test_all_billing_counters_are_required_and_nonnegative(self):
        def ledger(rows):
            return json.dumps({"data": {"billing": {"accounts": rows}}})

        valid = dict(
            requests=1,
            input_tokens=3,
            output_tokens=5,
            cache_read_tokens=8,
            cache_creation_tokens=13,
        )
        self.assertEqual(matrix.billing_counts(ledger([]))["accounts"], 0)
        self.assertEqual(
            matrix.billing_counts(ledger([valid, valid]))["input_tokens"], 6
        )
        for changed in (
            {"requests": -1},
            {"input_tokens": True},
            {"cache_read_tokens": None},
        ):
            with self.assertRaises(AssertionError):
                matrix.billing_counts(ledger([{**valid, **changed}]))
        with self.assertRaises(KeyError):
            matrix.billing_counts(ledger([{}]))

    def test_empty_or_mismatched_pages_must_not_pass(self):
        sample = {"status": 200, "ledger": {"requests": 2}}
        for n in (0, 1):
            first = {"status": 200, "ledger": {"requests": n}}
            with (
                patch.object(
                    matrix, "panel", side_effect=[first, sample if n else first]
                ),
                patch.object(matrix, "monotonic", side_effect=[0, 31]),
                self.assertRaisesRegex(AssertionError, "populated ledger"),
            ):
                matrix.check_ledger(1, "dummy", {})
        output = {}
        with (
            patch.object(matrix, "panel", return_value=sample),
            patch("builtins.print"),
        ):
            matrix.check_ledger(1, "dummy", output)
        self.assertEqual(len(output), 2)
        self.assertTrue(all("?refresh=1" in name for name in output))
