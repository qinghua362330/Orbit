"""All fixtures are synthetic. No account, network, keychain or CLI is used."""

import json
import sqlite3
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from meter import UsageLedger

A, B = "owner-a", "owner-b"
S1 = "00112233-4455-4677-8899-aabbccddeeff"
S2 = "11223344-5566-4778-899a-bbccddeeff00"


def usage(plain=10, output=5, read=20, written=10):
    return {
        "input_tokens": plain,
        "output_tokens": output,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": written,
    }


def record(db, request_id, **kwargs):
    values = {
        "owner": A,
        "session": S1,
        "model": "sonnet",
        "route": "/v1/messages",
        "usage": usage(),
        "elapsed_ms": 250,
        "first_ms": 50.5,
        "reused": False,
        "status": "ok",
    }
    return db.record(request_id=request_id, **{**values, **kwargs})


class TestUsageLedger(unittest.TestCase):
    def open_db(self, path=None):
        db = UsageLedger(path)
        self.addCleanup(db.close)
        return db

    def temp_path(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return Path(folder.name) / "private" / "usage.sqlite"

    def test_receipt_is_exact_even_when_a_later_turn_already_finished(self):
        db = self.open_db()
        record(db, "req_a", usage=usage(7, 5, 13, 2))
        record(db, "req_b", usage=usage(20, 2, 18, 1))
        record(db, "req_a", owner=B, usage=usage(150, 100, 0, 0))
        report = db.report(A, limit=1, request_id="req_a")
        self.assertEqual([r["request_id"] for r in report["recent"]], ["req_a"])
        self.assertEqual(report["totals"]["requests"], 1)
        self.assertEqual(report["totals"]["cache_read_input_tokens"], 13)
        self.assertEqual(report["recent"][0]["input_tokens"], 7)
        self.assertEqual(db.report(A, request_id="missing")["recent"], [])

    def test_long_context_models_keep_their_receipts_and_strict_ids(self):
        db = self.open_db()
        for n, model in enumerate(
            ("opus[1m]", "sonnet[1m]", "claude-opus-5-6[1m]", "deepseek-flash")
        ):
            request_id = f"req_{n}"
            self.assertTrue(record(db, request_id, model=model))
            (row,) = db.report(A, request_id=request_id)["recent"]
            self.assertEqual(row["model"], model)
            self.assertEqual(row["total_tokens"], 45)
        for model in ("opus[1m][1m]", "haiku[1m]", "opus[extra]", "sk-raw[1m]", None):
            with self.subTest(model=model), self.assertRaises(ValueError):
                record(db, "invalid", model=model)
        with self.assertRaises(ValueError):
            record(db, "req_[1m]")
        with self.assertRaises(ValueError):
            record(db, "invalid", session="id[1m]")
        self.assertEqual(db.report(A)["totals"]["requests"], 4)

    def test_empty_and_zero_input(self):
        db = self.open_db()
        report = db.report(A)
        self.assertEqual(report["recent"], [])
        self.assertEqual(report["today"], report["totals"])
        self.assertEqual(report["totals"]["total_tokens"], 0)
        self.assertIsNone(report["totals"]["cache_hit_rate"])
        self.assertIsNone(report["totals"]["p50_first_ms"])
        record(db, "zero", usage=usage(0, 1, 0, 0))
        totals = db.report(A)["totals"]
        self.assertEqual(totals["unknown_usage"], 0)
        self.assertIsNone(totals["cache_hit_rate"])
        record(db, "cold", usage=usage(3, 1, 0, 2))
        self.assertEqual(db.report(A)["totals"]["cache_hit_rate"], 0)

    def test_timing_fields_are_nullable_on_upgrade_and_idempotent(self):
        path = self.temp_path()
        legacy = self.open_db(path)
        record(legacy, "old")
        timing = dict(
            intake_ms=4,
            dispatch_ms=5,
            cli_init_ms=9,
            message_start_ms=22,
            first_block_ms=40,
        )
        stages = ("history_mode", "first_block_kind", *timing)
        for name in stages:
            legacy._db.execute(f"ALTER TABLE usage_log DROP COLUMN {name}")
        legacy.close()
        current = self.open_db(path)
        self.assertTrue(
            record(
                current,
                "new",
                history_mode="imported",
                first_block_kind="thinking",
                timing=timing,
            )
        )
        self.assertFalse(record(current, "new", history_mode="warm", timing={}))
        rows = {row["request_id"]: row for row in current.report(A)["recent"]}
        self.assertTrue(all(rows["old"][k] is None for k in stages))
        self.assertEqual(rows["new"]["history_mode"], "imported")
        self.assertEqual(rows["new"]["first_block_kind"], "thinking")
        self.assertEqual({k: rows["new"][k] for k in timing}, timing)
        self.assertEqual(current.report(B)["recent"], [])

    def test_cache_ttl_receipts_survive_upgrade_without_double_counting_or_new_charges(self):
        path = self.temp_path()
        db = self.open_db(path)
        record(db, "old")
        for name in ("cache_creation_5m_tokens", "cache_creation_1h_tokens", "reported_model"):
            db._db.execute(f"ALTER TABLE usage_log DROP COLUMN {name}")
        db.close()
        db = self.open_db(path)
        sample = usage()
        sample["cache_creation"] = {
            "ephemeral_5m_input_tokens": 4,
            "ephemeral_1h_input_tokens": 6,
            "secret": "irrelevant",
        }
        sample["reported_model"] = "claude-sonnet-5-5"
        self.assertTrue(record(db, "both", usage=sample))
        self.assertFalse(record(db, "both", usage=usage()))
        self.assertTrue(record(db, "nosum", usage={
            k: n for k, n in sample.items() if k != "cache_creation_input_tokens"
        }))
        report = db.report(A)
        self.assertEqual(report["totals"]["total_tokens"], 135)
        self.assertEqual(report["totals"]["cache_hit_rate"], 0.5)
        recent = {r["request_id"]: r for r in report["recent"]}
        for key in ("both", "nosum"):
            row = recent[key]
            self.assertEqual(row["reported_model"], "claude-sonnet-5-5")
            self.assertEqual(row["cache_creation_5m_tokens"], 4)
            self.assertEqual(row["cache_creation_1h_tokens"], 6)
            self.assertEqual(row["cache_creation_input_tokens"], 10)
            self.assertEqual(row["total_tokens"], 45)
            self.assertFalse(row["unknown_usage"])
        self.assertIsNone(recent["old"]["cache_creation_1h_tokens"])
        self.assertNotIn("irrelevant", json.dumps(report))
        self.assertEqual(db.report(B)["recent"], [])

    def test_conflicting_invalid_or_missing_buckets_cannot_poison_a_receipt(self):
        db = self.open_db()
        for i, value in enumerate((9, -1, False, 2**63, "3", None)):
            sample = usage()
            sample["cache_creation"] = {
                "ephemeral_5m_input_tokens": 2,
                "ephemeral_1h_input_tokens": value,
            }
            sample["reported_model"] = "untrusted"
            record(db, f"bad_{i}", usage=sample)
        for row in db.report(A)["recent"]:
            self.assertIsNone(row["cache_creation_5m_tokens"])
            self.assertIsNone(row["cache_creation_1h_tokens"])
            self.assertIsNone(row["reported_model"])
            self.assertEqual(row["total_tokens"], 45)

    def test_rolling_health_is_independent_of_today_recent_limit_and_other_owners(self):
        db = self.open_db()
        now = 2_000_000_000
        with patch("meter.time.time", return_value=now) as clock:
            for dt, status in [
                (-86401, "error"),
                (-86400, "ok"),
                (-84600, "tool"),
                (-1801, "error"),
                (-1800, "ok"),
                (-2, "cancelled"),
                (0, "error"),
                (1, "error"),
            ]:
                clock.return_value = now + dt
                record(db, "request_" + str(dt), status=status)
            clock.return_value = now
            record(db, "another", owner=B, status="error")
            record(db, "other_session", session=S2, status="ok")
            report = db.report(A, 0, S1, since_ms=now * 1000, health=True)
            buckets = report["health_24h"]
            self.assertEqual(len(buckets), 48)
            self.assertEqual(buckets[:2], [[1, 0], [1, 0]])
            self.assertEqual(buckets[-2:], [[0, 1], [1, 1]])
            self.assertEqual(sum(sum(b) for b in buckets), 5)
            self.assertEqual(report["recent"], [])
            self.assertNotIn("health_24h", db.report(A))
            self.assertEqual(db.report(A, health=True)["health_24h"][-1], [2, 1])

    def test_totals_weighted_hits_and_percentiles(self):
        db = self.open_db()
        record(db, "a", first_ms=20, status="tool")
        record(db, "b", first_ms=80, reused=True, usage=usage(60, 4, 0, 0))
        record(db, "c", first_ms=None, status="error", usage=None)
        record(db, "d", first_ms=None, status="cancelled", usage=None)
        report = db.report(A, limit=1)
        self.assertEqual(len(report["recent"]), 1)
        self.assertEqual(report["recent"][0]["request_id"], "d")
        self.assertEqual(
            report["totals"],
            {
                "requests": 4,
                "errors": 1,
                "cancelled": 1,
                "reused": 1,
                "input_tokens": 70,
                "output_tokens": 9,
                "cache_read_input_tokens": 20,
                "cache_creation_input_tokens": 10,
                "total_tokens": 109,
                "unknown_usage": 2,
                "p50_first_ms": 50,
                "cache_hit_rate": 0.2,
            },
        )
        record(db, "e", first_ms=21.5)
        self.assertEqual(db.report(A)["totals"]["p50_first_ms"], 21.5)
        self.assertEqual(db.report(A, limit=0)["recent"], [])
        json.dumps(report, allow_nan=False)

    def test_unknown_usage_is_not_an_observed_cache_miss_or_hit(self):
        db = self.open_db()
        record(db, "a", usage={"input_tokens": 100, "output_tokens": 5})
        record(db, "b", usage={"cache_read_input_tokens": 200, "input_tokens": 0})
        record(db, "c", usage=usage(0, None, None, 0))
        record(db, "d", usage=usage(-1, True, "123", "0"))
        report = db.report(A)
        self.assertIsNone(report["totals"]["cache_hit_rate"])
        self.assertEqual(report["totals"]["unknown_usage"], 4)
        self.assertEqual(report["totals"]["input_tokens"], 100)
        self.assertEqual(report["totals"]["cache_read_input_tokens"], 200)
        for row in report["recent"]:
            self.assertIsNone(row["cache_hit_rate"])
            self.assertTrue(row["unknown_usage"])
        self.assertIsNone(report["recent"][-1]["cache_read_input_tokens"])
        record(db, "e", usage=usage(10, 1, 30, 10))
        self.assertEqual(db.report(A)["totals"]["cache_hit_rate"], 0.6)

    def test_session_and_owner_isolation(self):
        db = self.open_db()
        record(db, "one")
        record(db, "two", session=S2)
        record(db, "three", session=S2)
        record(db, "one", owner=B, usage=usage(9, 0, 0, 0))
        self.assertEqual(db.report(A)["totals"]["requests"], 3)
        self.assertEqual(db.report(A, session=S2)["totals"]["requests"], 2)
        self.assertEqual(db.report(B)["totals"]["total_tokens"], 9)
        self.assertEqual(db.report(B, session=S2)["totals"]["requests"], 0)
        self.assertNotIn("owner", db.report(A)["recent"][0])
        self.assertNotIn("owner-a", json.dumps(db.report(A)))

    def test_panel_refresh_reuses_only_unchanged_summaries(self):
        db = self.open_db()
        now = 2_000_000_000
        start = now * 1000
        with patch("meter.time.time", return_value=now) as clock:
            record(db, "one", first_ms=30)
            record(db, "other", owner=B, status="error", first_ms=100)
            with patch.object(db, "_summary", wraps=db._summary) as aggregate:
                first = db.report(A, 0, since_ms=start, health=True)
                self.assertEqual(first["health_24h"][-1], [1, 0])
                self.assertEqual(first["today"], first["totals"])
                self.assertEqual(aggregate.call_count, 1)
                first["totals"]["requests"] = -1
                first["today"]["p50_first_ms"] = -1
                clock.return_value = now + 86401
                again = db.report(A, 1, since_ms=start, health=True)
                self.assertEqual(aggregate.call_count, 1)
                self.assertEqual(again["totals"]["requests"], 1)
                self.assertEqual(again["today"]["p50_first_ms"], 30)
                self.assertEqual(again["health_24h"], [[0, 0]] * 48)
                self.assertEqual(again["recent"][0]["request_id"], "one")
            self.assertEqual(db.report(B, 0, since_ms=start)["totals"]["errors"], 1)
            self.assertEqual(db.report(A, 0, since_ms=start)["totals"]["errors"], 0)
            self.assertEqual(
                db.report(A, 0, since_ms=start + 1)["today"]["requests"], 0
            )
            record(db, "two", session=S2, first_ms=80, status="tool")
            combined = db.report(A, 0, since_ms=start + 1)
            self.assertEqual(combined["totals"]["p50_first_ms"], 55)
            self.assertEqual(combined["today"]["p50_first_ms"], 80)
            for selector in ({"request_id": "one"}, {"session": S1}):
                single = db.report(A, 0, since_ms=start + 1, **selector)
                self.assertEqual(single["totals"]["requests"], 1)
                self.assertEqual(single["today"]["requests"], 0)

    def test_panel_refresh_sees_other_connections_committing(self):
        path = self.temp_path()
        reader, writer = self.open_db(path), self.open_db(path)
        record(reader, "first", usage=None, first_ms=None)
        before = reader.report(A, 0, since_ms=0)
        self.assertEqual(before["totals"]["requests"], 1)
        record(writer, "second", first_ms=40)
        self.assertFalse(record(writer, "second", first_ms=99))
        after = reader.report(A, 0, since_ms=0)
        self.assertEqual(after, writer.report(A, 0, since_ms=0))
        self.assertEqual(after["totals"]["requests"], 2)
        self.assertEqual(after["totals"]["unknown_usage"], 1)
        self.assertEqual(after["totals"]["p50_first_ms"], 40)
        self.assertEqual(after["totals"]["total_tokens"], 45)

    def test_local_midnight_and_custom_since_boundary(self):
        db = self.open_db()
        day = int(datetime(2025, 1, 4).timestamp()) * 1000
        with patch("meter.time.time", return_value=day / 1000 - 1):
            record(db, "yesterday")
        with patch("meter.time.time", return_value=day / 1000):
            record(db, "first")
            record(db, "second")
            report = db.report(A)
        self.assertEqual(report["today"]["requests"], 2)
        self.assertEqual(report["totals"]["requests"], 3)
        self.assertEqual(
            [r["request_id"] for r in report["recent"]],
            ["second", "first", "yesterday"],
        )
        self.assertEqual(report["recent"][0]["created_ms"], day)
        self.assertEqual(db.report(A, since_ms=day + 1)["today"]["requests"], 0)
        self.assertEqual(db.report(A, since_ms=day - 1000)["today"]["requests"], 3)

    def test_permissions_persistence_and_sensitive_data(self):
        path = self.temp_path()
        db = self.open_db(path)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        extra = {
            "prompt": "fixture-prompt-private",
            "error": "fixture-error-private",
            "key": "sk-test-fixture-private",
        }
        self.assertTrue(record(db, "same", usage={**usage(), **extra}))
        db.close()
        for value in [A, *extra.values()]:
            self.assertNotIn(value.encode(), path.read_bytes())
        reopened = self.open_db(path)
        self.assertFalse(record(reopened, "same", usage=usage(1000)))
        self.assertEqual(reopened.report(A)["totals"]["total_tokens"], 45)

    def test_parallel_readers_writers_and_duplicate_ids(self):
        path = self.temp_path()
        first, second = self.open_db(path), self.open_db(path)

        def work(i):
            db = (first, second)[i % 2]
            written = record(db, f"request-{i % 17}")
            result = db.report(A)
            self.assertEqual(result["totals"]["requests"], len(result["recent"]))
            self.assertEqual(
                result["totals"]["total_tokens"], 45 * len(result["recent"])
            )
            return written

        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(work, range(85))), 17)
        self.assertEqual(len(first.report(A)["recent"]), 17)
        self.assertEqual(second.report(A)["totals"]["requests"], 17)

    def test_legacy_ledger_migration_preserves_receipts_and_full_sync(self):
        path = self.temp_path()
        original = self.open_db(path)
        record(original, "before")
        original.close()
        old = sqlite3.connect(path)
        try:
            self.assertEqual(
                old.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete"
            )
        finally:
            old.close()
        current = self.open_db(path)
        self.assertEqual(
            current._db.execute("PRAGMA journal_mode").fetchone()[0], "wal"
        )
        self.assertEqual(current._db.execute("PRAGMA synchronous").fetchone()[0], 2)
        self.assertFalse(record(current, "before"))
        self.assertTrue(record(current, "after"))
        for suffix in ("-wal", "-shm"):
            file = path.with_name(path.name + suffix)
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
        self.assertEqual(current.report(A)["totals"]["requests"], 2)

    def test_unsafe_journal_sidecar_is_refused(self):
        for suffix in ("-wal", "-shm", "-journal"):
            path = self.temp_path()
            path.parent.mkdir(mode=0o700)
            target = path.with_suffix(".fixture")
            target.write_bytes(b"untouched")
            path.with_name(path.name + suffix).symlink_to(target)
            with self.assertRaises(ValueError):
                UsageLedger(path)
            self.assertEqual(target.read_bytes(), b"untouched")

    def test_unsafe_storage_and_untrusted_metadata(self):
        path = self.temp_path()
        path.parent.mkdir(mode=0o700)
        target = path.with_suffix(".txt")
        target.write_bytes(b"test")
        path.symlink_to(target)
        with self.assertRaises(ValueError):
            UsageLedger(path)
        self.assertEqual(target.read_bytes(), b"test")
        target.chmod(0o644)
        with self.assertRaises(ValueError):
            UsageLedger(target)
        db = self.open_db()
        for metadata in (
            {"status": "error with details"},
            {"route": "/v1/messages?key=fixture"},
            {"model": "sk-test-raw"},
            {"first_ms": float("nan")},
            {"timing": {"cli_init_ms": float("inf")}},
            {"timing": {"dispatch_ms": -1}},
            {"timing": {"first_block_ms": True}},
            {"timing": {"text": "never persist"}},
            {"history_mode": "debug details"},
            {"first_block_kind": "private name"},
        ):
            with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                record(db, "bad", **metadata)
        self.assertEqual(db.report(A)["totals"]["requests"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
