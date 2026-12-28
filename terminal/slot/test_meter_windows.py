"""Offline window checks. From terminal/slot run
python3 -B -m unittest test_meter_windows
python3 -B -c 'import test_meter_windows as w; w.benchmark()'
"""

import json
import sqlite3
import statistics
import time
import unittest
from unittest.mock import patch

import meter
from test_meter import A, B, S1, S2, record, usage

NOW = 2_000_000_000
DAY = 86_400
WEEK = 7 * DAY
MONTH = 30 * DAY
MODEL = "claude-sonnet-5-6[1m]"
COUNTS = (
    "requests", "total_tokens", "unknown_usage", "input_tokens", "output_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens",
)


class TestWindows(unittest.TestCase):
    def setUp(self):
        self.clock = self.enter_patch(patch("meter.time.time", return_value=NOW))
        self.db = meter.UsageLedger()
        self.addCleanup(self.db.close)

    def enter_patch(self, obj):
        self.addCleanup(obj.stop)
        return obj.start()

    def at(self, seconds, request_id, **kwargs):
        self.clock.return_value = seconds
        try:
            return record(self.db, request_id, **kwargs)
        finally:
            self.clock.return_value = NOW

    def read(self, owner=A, **kwargs):
        return self.db.report(owner, windows=True, **kwargs)["windows"]

    def trace(self):
        queries = []
        self.db._db.set_trace_callback(queries.append)
        self.addCleanup(self.db._db.set_trace_callback, None)
        return queries

    def test_opt_in_empty_and_unchanged_receipt_contract(self):
        legacy = self.db.report(A, health=True)
        self.assertEqual(set(legacy), {"totals", "today", "recent", "health_24h"})
        report = self.db.report(A, health=True, windows=True)
        windows = report.pop("windows")
        self.assertEqual(report, legacy)
        self.assertEqual(set(windows), {"week", "month"})
        for name, row in windows.items():
            self.assertEqual(set(row), {*COUNTS, "models", "since_ms", "basis"})
            self.assertTrue(all(row[key] == 0 for key in COUNTS))
            self.assertEqual(row["models"], [])
            self.assertNotIn("models", self.read(limit=0)[name])

    def test_rolling_start_and_end_are_inclusive_and_independent_of_since(self):
        for i, offset in enumerate(
            (-MONTH - 0.001, -MONTH, -WEEK - 0.001, -WEEK, 0, 0.001)
        ):
            self.at(NOW + offset, f"r{i}")
        report = self.db.report(A, limit=1, since_ms=0, windows=True)
        self.assertEqual(report["today"]["requests"], 6)
        self.assertEqual(len(report["recent"]), 1)
        for name, duration, basis, count in (
            ("week", WEEK, "rolling_7d", 2),
            ("month", MONTH, "rolling_30d", 4),
        ):
            row = report["windows"][name]
            self.assertEqual(row["basis"], basis)
            self.assertEqual(row["since_ms"], (NOW - duration) * 1000)
            self.assertEqual(row["requests"], count)
            self.assertEqual(row["total_tokens"], count * 45)
            self.assertEqual(row["models"][0]["kind"], "unreported")

    def test_subscription_reset_and_fallback(self):
        for i, offset in enumerate((-WEEK, -3 * DAY, -1, 0)):
            self.at(NOW + offset, f"r{i}")
        for reset, age, count in (
            (NOW + 4 * DAY, 3 * DAY, 3),
            (NOW - 3 * DAY, 3 * DAY, 3),
            (NOW, 0, 1),
            (NOW + WEEK, 0, 1),
            (NOW + WEEK - 0.5, 0.5, 1),
        ):
            with self.subTest(reset=reset):
                data = self.read(reset_at=reset)
                week = data["week"]
                self.assertEqual(week["basis"], "subscription")
                self.assertEqual(week["since_ms"], int((NOW - age) * 1000))
                self.assertEqual(week["requests"], count)
                self.assertEqual(data["month"]["requests"], 4)
        for reset in (
            NOW - WEEK, NOW - WEEK - 1, NOW + WEEK + 1, NOW * 1000, 10**800,
            None, True, False, str(NOW), {}, [], -1, 0, float("nan"), float("inf"),
        ):
            with self.subTest(reset=reset):
                week = self.read(reset_at=reset)["week"]
                self.assertEqual(week["basis"], "rolling_7d")
                self.assertEqual(week["since_ms"], (NOW - WEEK) * 1000)
                self.assertEqual(week["requests"], 4)

    def test_owner_request_session_and_idempotence(self):
        self.assertTrue(record(self.db, "same", usage=usage(1, 0, 0, 0)))
        self.assertFalse(record(self.db, "same"))
        self.assertTrue(record(self.db, "same", owner=B))
        record(self.db, "another", session=S2, usage=usage(2, 0, 0, 0))
        for owner, filters, tokens in (
            (A, {}, 3), (A, {"session": S1}, 1), (B, {"request_id": "same"}, 45),
            (A, {"request_id": "same", "session": S2}, 0),
            (A, {"request_id": "another", "session": S2}, 2), (B, {"session": S2}, 0),
            (A, {"request_id": "absent"}, 0),
        ):
            data = self.read(owner, **filters)
            for row in data.values():
                self.assertEqual(row["total_tokens"], tokens)
            encoded = json.dumps(data)
            for label in (A, B, S1, S2, "same", "another"):
                self.assertNotIn(label, encoded)

    def test_group_actual_model_only_partial_counters_and_no_price(self):
        sample = dict(usage(), reported_model=MODEL, cache_creation={
            "ephemeral_5m_input_tokens": 1, "ephemeral_1h_input_tokens": 9,
        })
        record(self.db, "handoff", model="opus", usage=sample, status="tool")
        record(self.db, "partial", usage={"reported_model": MODEL, "output_tokens": 7})
        record(self.db, "cancelled", status="cancelled", usage=None)
        record(self.db, "failed", status="error", usage=usage(0, 0, 0, 0))
        for row in self.read(limit=1).values():
            self.assertEqual([row[k] for k in COUNTS], [4, 52, 2, 10, 12, 20, 10])
            known, missing = row["models"]
            self.assertEqual(known["kind"], "reported")
            self.assertEqual(known["reported_model"], MODEL)
            self.assertEqual([known[k] for k in COUNTS], [2, 52, 1, 10, 12, 20, 10])
            self.assertEqual(missing["kind"], "unreported")
            self.assertIsNone(missing["reported_model"])
            self.assertEqual([missing[k] for k in COUNTS], [2, 0, 1, 0, 0, 0, 0])
            self.assertNotIn("cost", json.dumps(row))

    def test_naming_cap_is_per_window_and_never_loses_counts(self):
        for i in range(11):
            sample = dict(usage(i, 0, 0, 0), reported_model=f"claude-opus-5-{i}")
            record(self.db, f"r{i}", usage=sample)
        record(self.db, "unknown", usage=None)
        self.at(NOW - 9 * DAY, "older", usage=dict(usage(), reported_model=MODEL))
        data = self.read(limit=1)
        for name, row in data.items():
            models = row["models"]
            self.assertEqual(len(models), 10)
            self.assertEqual([m["kind"] for m in models[-2:]], ["unreported", "other"])
            self.assertTrue(all(m["reported_model"] is None for m in models[-2:]))
            self.assertEqual(models[-1]["requests"], 3 if name == "week" else 4)
            self.assertEqual(models[-1]["total_tokens"], 3 if name == "week" else 6)
            for key in COUNTS:
                self.assertEqual(sum(m[key] for m in models), row[key])
        self.assertEqual(data["week"]["models"][0]["reported_model"], "claude-opus-5-10")
        self.assertEqual(data["month"]["models"][0]["reported_model"], MODEL)

    def test_migration_and_invalid_legacy_metadata(self):
        # Empty, in-memory pre-migration schema. The old reader can still
        # append rows omitting reported_model after the upgrade.
        memory = meter.private_connection(None)
        self.addCleanup(memory.close)
        memory.executescript(meter._SCHEMA)
        insert = """INSERT INTO usage_log
            (owner, request_id, created_ms, model, route, status, reused)
            VALUES (?, ?, ?, 'opus', '/v1/messages', 'ok', 0)"""
        memory.execute(insert, (meter._owner(A), "legacy", NOW * 1000))
        with patch("meter.private_connection", return_value=memory):
            upgraded = meter.UsageLedger()
        self.addCleanup(upgraded.close)
        memory.execute(insert, (meter._owner(A), "rollback", NOW * 1000))
        for n, label in enumerate(("opus", "claude-x\n", "claude-invalid:secret",
                                   "sk-secret", "claude-" + "a" * 97, b"claude-opus-5")):
            record(upgraded, f"malformed{n}")
            memory.execute(
                "UPDATE usage_log SET reported_model = ? WHERE request_id = ?",
                (label, f"malformed{n}"),
            )
        report = upgraded.report(A, windows=True)
        self.assertNotIn("secret", json.dumps(report))
        for row in report["windows"].values():
            (group,) = row["models"]
            self.assertEqual(group["kind"], "unreported")
            self.assertIsNone(group["reported_model"])
            self.assertEqual(group["requests"], 8)
            self.assertEqual(group["unknown_usage"], 2)

    def test_cache_respects_time_clock_reversal_limit_and_mutable_output(self):
        self.at(NOW - MONTH, "month")
        self.at(NOW - WEEK, "week")
        self.at(NOW + 10, "future")
        initial = self.read()
        initial["week"]["models"][0]["requests"] = 999
        self.assertEqual(self.read()["week"]["models"][0]["requests"], 1)
        self.clock.return_value = NOW + 1
        data = self.read()
        self.assertEqual(data["week"]["requests"], 0)
        self.assertEqual(data["month"]["requests"], 1)
        self.clock.return_value = NOW + 10
        self.assertEqual(self.read()["week"]["requests"], 1)
        self.clock.return_value = NOW - 1
        self.assertEqual(self.read()["month"]["requests"], 2)
        self.assertNotIn("models", self.read(limit=0)["week"])
        self.assertEqual(self.read()["week"]["models"][0]["requests"], 1)
        record(self.db, "written")
        self.assertEqual(self.read()["week"]["requests"], 2)

    def test_unfiltered_cache_tracks_another_connection(self):
        uri = f"file:meter-{id(self)}?mode=memory&cache=shared"
        conns = [sqlite3.connect(uri, uri=True, isolation_level=None) for _ in range(2)]
        for conn in conns:
            conn.row_factory = sqlite3.Row
            self.addCleanup(conn.close)
        with patch("meter.private_connection", side_effect=conns):
            reader, writer = meter.UsageLedger(), meter.UsageLedger()
        self.addCleanup(reader.close)
        self.addCleanup(writer.close)
        self.assertEqual(reader.report(A, windows=True)["windows"]["week"]["requests"], 0)
        record(writer, "concurrent")
        self.assertEqual(reader.report(A, windows=True)["windows"]["week"]["requests"], 1)

    def test_sql_uses_filtered_index_one_read_snapshot_and_no_extra_median(self):
        record(self.db, "id")
        queries = self.trace()
        for filters, expected in (
            ({}, "usage_by_owner"),
            ({"session": S1}, "usage_by_session"),
            ({"request_id": "id"}, "request_id=?"),
        ):
            queries.clear()
            self.read(limit=0, **filters)
            self.assertEqual(queries[0], "BEGIN")
            self.assertEqual(queries[-1], "ROLLBACK")
            (query,) = [q for q in queries if "AS week_requests" in q]
            self.assertNotIn("GROUP BY", query)
            self.assertNotIn("ORDER BY", query)
            self.assertNotIn("reported_model", query)
            plan = [r[3] for r in self.db._db.execute("EXPLAIN QUERY PLAN " + query)]
            self.assertIn(expected, " ".join(plan))
            self.assertFalse(any("SCAN " in line or "TEMP" in line for line in plan))
        queries.clear()
        self.read(limit=1)
        (query,) = [q for q in queries if "AS week_requests" in q]
        self.assertIn("GROUP BY reported_model", query)
        queries.clear()
        self.clock.return_value = NOW + 15
        self.assertNotIn("models", self.read(limit=0)["week"])
        self.assertIn("models", self.read(limit=1)["week"])
        self.assertFalse(any("AS week_requests" in q for q in queries))


def benchmark():
    """One hundred thousand synthetic receipts, no CLI, files or network."""
    db = meter.UsageLedger()
    try:
        db._db.execute(
            """WITH RECURSIVE t(n) AS (
                 SELECT 0 UNION ALL SELECT n+1 FROM t WHERE n < 99999)
               INSERT INTO usage_log(owner, request_id, created_ms, session, model,
                 reported_model, route, status, reused, first_ms, elapsed_ms,
                 input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens)
               SELECT ?, 'r'||n, ?-n*30000, 's'||(n%4000), 'opus',
                 'claude-opus-5-'||(n%5), '/v1/messages', 'ok', 0, 500, 1000,
                 120, 45, 8, 1 FROM t""",
            (meter._owner(A), NOW * 1000),
        )
        with patch("meter.time.time", return_value=NOW) as clock:
            db.report(A, limit=0)
            for limit in (0, 50):
                for cached in (False, True):
                    elapsed = []
                    for n in range(10):
                        if not cached:
                            db._window_cache = None
                        clock.return_value = NOW + 1 + n + 10 * int(cached)
                        start = time.perf_counter()
                        result = db.report(A, limit=limit, windows=True)["windows"]
                        elapsed.append((time.perf_counter() - start) * 1000)
                        assert result["week"]["requests"] == 20160
                        assert result["month"]["requests"] == 86400
                    median = statistics.median(elapsed)
                    print(f"limit={limit} cached={cached} median={median:.3f}ms")
    finally:
        db.close()


if __name__ == "__main__":
    unittest.main()
