"""Private per-VM counters. All reports are scoped to the authenticated owner.

Each row represents one completed HTTP request (including a tool handoff).
Missing token fields remain NULL. Totals sum known values only. Cache hits are
weighted by input volume using only rows that report all three input counters.
"""

import copy
import hashlib
import math
import os
import re
import sqlite3
import stat
import threading
import time
from datetime import datetime
from pathlib import Path

_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
_CACHE_FIELDS = ("cache_creation_5m_tokens", "cache_creation_1h_tokens")
_ROUTES = ("/v1/messages", "/v1/chat/completions", "/v1/responses")
# The standalone host can read the ledger without the guest's schema stack.
_MODEL = re.compile(
    r"(?:haiku|deepseek-flash|(?:opus|sonnet|claude-[\w.-]{1,96})(?:\[1m\])?)",
    re.ASCII,
)
_STATUSES = ("ok", "tool", "error", "cancelled")
_HISTORY_MODES = ("new", "warm", "resumed", "imported", "tool")
_BLOCK_KINDS = ("thinking", "text", "tool", "other")
_TIMINGS = (
    "intake_ms",
    "dispatch_ms",
    "cli_init_ms",
    "message_start_ms",
    "first_block_ms",
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_log (
    owner BLOB NOT NULL,
    request_id TEXT NOT NULL,
    created_ms INTEGER NOT NULL,
    session TEXT,
    model TEXT NOT NULL,
    route TEXT NOT NULL,
    status TEXT NOT NULL,
    reused INTEGER NOT NULL,
    first_ms REAL,
    elapsed_ms REAL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_input_tokens INTEGER,
    cache_creation_input_tokens INTEGER,
    UNIQUE (owner, request_id)
);
CREATE INDEX IF NOT EXISTS usage_by_owner ON usage_log(owner, created_ms);
CREATE INDEX IF NOT EXISTS usage_by_session ON usage_log(owner, session, created_ms);
-- Cover the lifetime counters and read both middle observations in order.
-- NULL last keeps unmeasured requests in the totals. The distinct sort key
-- also prevents a scoped ORDER BY first_ms (even in an older reader) from
-- scanning an owner's full history instead of using its session/date index.
CREATE INDEX IF NOT EXISTS usage_by_latency ON usage_log(
    owner, first_ms IS NULL, first_ms, status, reused, input_tokens, output_tokens,
    cache_read_input_tokens, cache_creation_input_tokens
);
"""
_OWNER_SCOPE = "owner = ?"
_WEEK_MS = 7 * 86_400_000
_MONTH_MS = 30 * 86_400_000
_MODEL_LIMIT = 8
_WINDOW_FIELDS = ("requests", "unknown_usage", *_TOKEN_FIELDS, "total_tokens")
# One date-indexed scan covers the rolling month and its weekly subset.
# No latency sort, no session IDs and no application-side receipt iteration.
_WINDOW_SELECT = ",\n".join(
    f"{aggregate}{condition} AS {period}_{name}"
    for period, condition in (
        ("week", " FILTER (WHERE created_ms >= ?1)"),
        ("month", ""),
    )
    for name, aggregate in (
        ("requests", "COUNT(*)"),
        ("known", "COUNT(" + " + ".join(_TOKEN_FIELDS) + ")"),
        *((key, f"SUM({key})") for key in _TOKEN_FIELDS),
    )
)
# Adding a NULL counter makes a row ineligible for *both* sides of the ratio.
_SUMMARY = """
SELECT COUNT(*) AS requests,
       COALESCE(SUM(status = 'error'), 0) AS errors,
       COALESCE(SUM(status = 'cancelled'), 0) AS cancelled,
       COALESCE(SUM(reused), 0) AS reused,
       COALESCE(SUM(input_tokens), 0) AS input_tokens,
       COALESCE(SUM(output_tokens), 0) AS output_tokens,
       COALESCE(SUM(cache_read_input_tokens), 0) AS cache_read_input_tokens,
       COALESCE(SUM(cache_creation_input_tokens), 0) AS cache_creation_input_tokens,
       COUNT(*) - COUNT(complete_input + output_tokens) AS unknown_usage,
       SUM(CASE WHEN complete_input IS NOT NULL THEN cache_read_input_tokens END)
           AS counted_reads,
       SUM(complete_input) AS counted_input,
       COUNT(first_ms) AS measured
FROM (
    SELECT *, input_tokens + cache_read_input_tokens + cache_creation_input_tokens
              AS complete_input
    FROM usage_log WHERE {scope}
)
"""
_RECENT = """
SELECT request_id, created_ms, session, model, route, status, reused, first_ms,
       elapsed_ms, input_tokens, output_tokens, cache_read_input_tokens,
       cache_creation_input_tokens, cache_creation_5m_tokens, cache_creation_1h_tokens,
       reported_model, history_mode, first_block_kind,
       intake_ms, dispatch_ms, cli_init_ms, message_start_ms, first_block_ms
FROM usage_log WHERE {scope} ORDER BY created_ms DESC, rowid DESC LIMIT ?
"""


def _private_db(path):
    path = Path(path).absolute()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = path.parent.lstat()
    if (
        not stat.S_ISDIR(folder.st_mode)
        or folder.st_uid != os.getuid()
        or stat.S_IMODE(folder.st_mode) != 0o700
    ):
        raise ValueError("Usage ledger requires a private directory (0700)")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise ValueError("Usage ledger requires a private regular file (0600)")
    return path.as_uri() + "?mode=rw"


def private_connection(path, *, timeout=10):
    """Open a local, durable store without creating a journal per receipt."""
    target = ":memory:"
    if path is not None:
        path = Path(path).absolute()
        target = _private_db(path)
        for suffix in ("-wal", "-shm", "-journal"):
            sibling = path.with_name(path.name + suffix)
            if os.path.lexists(sibling):
                _private_db(sibling)
    db = sqlite3.connect(
        target, uri=True, timeout=timeout, check_same_thread=False, isolation_level=None
    )
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        if path is not None:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise ValueError("Durable storage requires a local WAL-capable disk")
            db.execute("PRAGMA synchronous=FULL")
        return db
    except BaseException:
        db.close()
        raise


def _owner(value):
    # Namespace the gateway digest, keeping it out of both SQLite and reports.
    if not isinstance(value, str) or not value:
        raise ValueError("Missing owner")
    return hashlib.sha256(b"usage-v1\0" + value.encode()).digest()


def _tag(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value)
        or value.lower().startswith("sk-")
    ):
        raise ValueError("Invalid usage metadata")
    return value


def _ms(value):
    if value is None:
        return None
    if (
        type(value) not in (int, float)
        or not 0 <= value < 2**63
        or not math.isfinite(value)
    ):
        raise ValueError("Expected nonnegative milliseconds")
    return value


def _midnight():
    # Use the OS timezone for the midnight instant, including DST transitions.
    now = datetime.fromtimestamp(time.time())
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    return int(midnight.timestamp() * 1000)


def _week_start(now, reset_at):
    # Same as extra_window_since in vm2-panel for a usable weekly reset.
    # The guest cache reports epoch seconds, never milliseconds. A reset
    # already passed can only anchor the immediately following period.
    if type(reset_at) in (int, float) and 0 < reset_at < 10_000_000_000:
        reset = int(reset_at * 1000)
        if now - _WEEK_MS < reset <= now + _WEEK_MS:
            return (reset - _WEEK_MS if reset > now else reset), "subscription"
    return now - _WEEK_MS, "rolling_7d"


def _reported_model(value):
    if isinstance(value, str) and value.startswith("claude-") and _MODEL.fullmatch(value):
        return value
    return None


def _window_totals(row, period):
    values = {name: row[f"{period}_{name}"] or 0 for name in _TOKEN_FIELDS}
    requests = row[f"{period}_requests"]
    return dict(
        values,
        requests=requests,
        unknown_usage=requests - row[f"{period}_known"],
        total_tokens=sum(values.values()),
    )


def _add_counts(target, counts):
    for key in _WINDOW_FIELDS:
        target[key] += counts[key]


def _model_group(groups, name, counts):
    # Only actual upstream identifiers may be named. Old receipts, missing
    # metadata and malformed IDs must never fall back to the requested alias.
    if name is None:
        _add_counts(groups["unreported"], counts)
        return
    top = groups["reported"]
    top.append(dict(counts, kind="reported", reported_model=name))
    top.sort(key=lambda item: (-item["total_tokens"], item["reported_model"]))
    if len(top) > _MODEL_LIMIT:
        _add_counts(groups["other"], top.pop())


def _cache_counts(usage, total):
    # A partial or contradictory sample cannot be used to split the price.
    # The two TTL counters are components of the aggregate, never extra input.
    sample = (usage or {}).get("cache_creation")
    if not isinstance(sample, dict):
        return total, None, None
    values = [
        sample.get(k) for k in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
    ]
    for n in values:
        if n is not None and (type(n) is not int or not 0 <= n < 2**63):
            return total, None, None
    if (None in values and total is None) or values == [None, None]:
        return total, None, None
    five, hour = (n or 0 for n in values)
    if five + hour >= 2**63 or (total is not None and five + hour != total):
        return total, None, None
    return five + hour, five, hour


def _detail(row):
    item = dict(row)
    item["reported_model"] = _reported_model(item["reported_model"])
    item["reused"] = bool(item["reused"])
    item["total_tokens"] = sum(item[k] or 0 for k in _TOKEN_FIELDS)
    item["unknown_usage"] = any(item[k] is None for k in _TOKEN_FIELDS)
    uncached, _, read, written = (item[k] for k in _TOKEN_FIELDS)
    size = 0 if None in (uncached, read, written) else uncached + read + written
    item["cache_hit_rate"] = read / size if size else None
    return item


class UsageLedger:
    """A single locked SQLite connection, in memory unless a private path is given."""

    def __init__(self, path=None):
        self._lock = threading.Lock()
        self._summary_cache = None
        self._window_cache = None
        self._db = private_connection(path)
        try:
            self._db.executescript(_SCHEMA)
            # Receipts from an older guest have no stage measurements. Keep
            # those NULL, also when an older binary writes after a rollback.
            self._db.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in self._db.execute("PRAGMA table_info(usage_log)")}
            for name in (
                "history_mode", "first_block_kind", "reported_model", *_TIMINGS, *_CACHE_FIELDS
            ):
                if name not in columns:
                    kind = "INTEGER" if name in _CACHE_FIELDS else "REAL" if name in _TIMINGS else "TEXT"
                    self._db.execute(f"ALTER TABLE usage_log ADD COLUMN {name} {kind}")
            self._db.commit()
        except BaseException:
            self._db.close()
            raise

    def record(
        self,
        *,
        owner,
        session,
        model,
        route,
        request_id,
        usage,
        first_ms,
        elapsed_ms,
        reused,
        status,
        history_mode=None,
        first_block_kind=None,
        timing=None,
    ):
        """Return True for a new record and False for an idempotent replay."""
        if route not in _ROUTES or status not in _STATUSES:
            raise ValueError("Invalid usage route or status")
        # Model IDs can include a validated context modifier such as [1m].
        # Do not loosen the grammar for request IDs or session tags.
        if not isinstance(model, str) or not _MODEL.fullmatch(model):
            raise ValueError("Invalid usage model")
        if history_mode is not None and history_mode not in _HISTORY_MODES:
            raise ValueError("Invalid history mode")
        if first_block_kind is not None and first_block_kind not in _BLOCK_KINDS:
            raise ValueError("Invalid block kind")
        if timing is None:
            timing = {}
        if not isinstance(timing, dict) or timing.keys() - set(_TIMINGS):
            raise ValueError("Invalid timing metadata")
        if usage is not None and not isinstance(usage, dict):
            raise ValueError("Expected usage object or None")
        # Do not serialize usage wholesale. It can contain arbitrary provider data.
        counters = []
        for key in _TOKEN_FIELDS:
            n = usage.get(key) if usage else None
            counters.append(n if type(n) is int and 0 <= n < 2**63 else None)
        counters[-1], five, hour = _cache_counts(usage, counters[-1])
        reported = _reported_model((usage or {}).get("reported_model"))
        fields = (
            _owner(owner),
            _tag(request_id),
            int(time.time() * 1000),
            _tag(session) if session is not None else None,
            model,
            route,
            status,
            int(bool(reused)),
            _ms(first_ms),
            _ms(elapsed_ms),
            *counters,
            five,
            hour,
            reported,
            history_mode,
            first_block_kind,
            *(_ms(timing.get(k)) for k in _TIMINGS),
        )
        with self._lock:
            cursor = self._db.execute(
                """INSERT INTO usage_log
                   (owner, request_id, created_ms, session, model, route, status,
                    reused, first_ms, elapsed_ms, input_tokens, output_tokens,
                    cache_read_input_tokens, cache_creation_input_tokens,
                    cache_creation_5m_tokens, cache_creation_1h_tokens, reported_model,
                    history_mode, first_block_kind, intake_ms, dispatch_ms,
                    cli_init_ms, message_start_ms, first_block_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                           ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(owner, request_id) DO NOTHING""",
                fields,
            )
            return cursor.rowcount == 1

    def _summary(self, scope, params):
        result = dict(self._db.execute(_SUMMARY.format(scope=scope), params).fetchone())
        read, size = result.pop("counted_reads"), result.pop("counted_input")
        result["cache_hit_rate"] = read / size if size else None
        result["total_tokens"] = sum(result[k] for k in _TOKEN_FIELDS)
        count = result.pop("measured")
        result["p50_first_ms"] = None
        if count:
            # Averages both middle observations for even sample sizes.
            # COUNT(first_ms) excludes NULL so both offsets land before the
            # unmeasured tail in the owner index. Filtered sets sort separately.
            order = (
                "ORDER BY first_ms IS NULL, first_ms"
                if scope == _OWNER_SCOPE
                else "AND first_ms IS NOT NULL ORDER BY first_ms"
            )
            result["p50_first_ms"] = self._db.execute(
                f"""SELECT AVG(first_ms) FROM (
                    SELECT first_ms FROM usage_log WHERE {scope} {order}
                    LIMIT ? OFFSET ?)""",
                (*params, 2 - count % 2, (count - 1) // 2),
            ).fetchone()[0]
        return result

    def _summaries(self, scope, params, start):
        # Only unfiltered owner totals repeat on each panel refresh. Keep one
        # pair of scalar summaries, never receipts or rolling health buckets.
        stamp = None
        if scope == _OWNER_SCOPE:
            # Read inside the report transaction. data_version detects other
            # writers (including an older guest), total_changes our own writes.
            version = self._db.execute("PRAGMA data_version").fetchone()[0]
            stamp = (params[0], start, version, self._db.total_changes)
            if self._summary_cache and self._summary_cache[0] == stamp:
                _, totals, today = self._summary_cache
                return totals.copy(), today.copy()

        totals = self._summary(scope, params)
        if (
            stamp
            and not self._db.execute(
                "SELECT 1 FROM usage_log WHERE owner = ? AND created_ms < ? LIMIT 1",
                (params[0], start),
            ).fetchone()
        ):
            today = totals.copy()
        else:
            today = self._summary(scope + " AND created_ms >= ?", [*params, start])
        if stamp:
            self._summary_cache = stamp, totals.copy(), today.copy()
        return totals, today

    def _crossed(self, owner, start, stop):
        # A rolling cutoff can pass a receipt even without another write.
        return start != stop and self._db.execute(
            "SELECT 1 FROM usage_log WHERE owner = ? AND created_ms >= ? "
            "AND created_ms < ? LIMIT 1",
            (owner, min(start, stop), max(start, stop)),
        ).fetchone() is not None

    def _windows(self, scope, params, reset_at, detail):
        now = int(time.time() * 1000)
        week, basis = _week_start(now, reset_at)
        month = now - _MONTH_MS
        bounds = (week, month, now + 1)
        stamp = None
        if scope == _OWNER_SCOPE:
            # Reuse one small, owner-scoped aggregate only. Verify the read
            # snapshot and all three boundaries with covering index probes.
            version = self._db.execute("PRAGMA data_version").fetchone()[0]
            stamp = (params[0], version, self._db.total_changes)
            if self._window_cache and self._window_cache[0] == stamp:
                _, previous, cached = self._window_cache
                sufficient = not detail or "models" in cached["week"]
                if sufficient and not any(
                    self._crossed(params[0], old, new)
                    for old, new in zip(previous, bounds)
                ):
                    result = copy.deepcopy(cached)
                    if not detail:
                        for window in result.values():
                            window.pop("models", None)
                    result["week"].update(since_ms=week, basis=basis)
                    result["month"]["since_ms"] = month
                    return result

        result = {
            "week": dict.fromkeys(_WINDOW_FIELDS, 0),
            "month": dict.fromkeys(_WINDOW_FIELDS, 0),
        }
        result["week"].update(since_ms=week, basis=basis)
        result["month"].update(since_ms=month, basis="rolling_30d")
        select = group = ""
        if detail:
            select = "reported_model, "
            group = " GROUP BY reported_model"
            groups = {
                period: {
                    "reported": [],
                    "unreported": dict.fromkeys(_WINDOW_FIELDS, 0),
                    "other": dict.fromkeys(_WINDOW_FIELDS, 0),
                }
                for period in result
            }
        rows = self._db.execute(
            f"SELECT {select}{_WINDOW_SELECT} FROM usage_log WHERE {scope} "
            f"AND created_ms BETWEEN ? AND ?{group}",
            (week, *params, month, now),
        )
        for row in rows:
            for period, window in result.items():
                counts = _window_totals(row, period)
                _add_counts(window, counts)
                if detail and counts["requests"]:
                    name = _reported_model(row["reported_model"])
                    _model_group(groups[period], name, counts)
        if detail:
            for period, window in result.items():
                models = groups[period]
                window["models"] = models["reported"]
                for kind in ("unreported", "other"):
                    if models[kind]["requests"]:
                        window["models"].append(
                            dict(models[kind], kind=kind, reported_model=None)
                        )
        if stamp:
            self._window_cache = stamp, bounds, copy.deepcopy(result)
        return result

    def _health(self, scope, params):
        # Match the panel's rolling 24-hour timeline. A tool handoff is a
        # successful API reply. A client cancellation is not an upstream error.
        now = int(time.time() * 1000)
        width = 30 * 60_000
        start = now - 48 * width
        buckets = [[0, 0] for _ in range(48)]
        for index, ok, errors in self._db.execute(
            f"""SELECT MIN(47, (created_ms - ?) / ?) AS bucket,
                      SUM(status IN ('ok', 'tool')), SUM(status = 'error')
                 FROM usage_log
                WHERE {scope} AND created_ms BETWEEN ? AND ?
                GROUP BY bucket""",
            (start, width, *params, start, now),
        ):
            buckets[index] = [ok, errors]
        return buckets

    def report(
        self,
        owner,
        limit=50,
        session=None,
        *,
        since_ms=None,
        request_id=None,
        health=False,
        windows=False,
        reset_at=None,
    ):
        """Return a consistent snapshot. since_ms controls only today's totals.

        Opt in to the seven-day subscription (or rolling) and rolling 30-day
        windows with a cached weekly reset in seconds. A zero recent limit
        skips grouping by model as well as reading individual receipts.
        """
        if type(limit) is not int or not 0 <= limit <= 1000:
            raise ValueError("Expected a limit between 0 and 1000")
        start = _midnight() if since_ms is None else _ms(since_ms)
        scope = _OWNER_SCOPE
        params = [_owner(owner)]
        if request_id is not None:
            scope += " AND request_id = ?"
            params.append(_tag(request_id))
        if session is not None:
            scope += " AND session = ?"
            params.append(_tag(session))
        with self._lock:
            # Keep aggregates and recent entries consistent with concurrent writers
            # in other processes sharing the same database.
            self._db.execute("BEGIN")
            try:
                totals, today = self._summaries(scope, params, start)
                result = {
                    "totals": totals,
                    "today": today,
                    "recent": [
                        _detail(row)
                        for row in self._db.execute(
                            _RECENT.format(scope=scope), (*params, limit)
                        )
                    ],
                }
                if health:
                    result["health_24h"] = self._health(scope, params)
                if windows:
                    result["windows"] = self._windows(scope, params, reset_at, limit > 0)
                return result
            finally:
                self._db.rollback()

    def close(self):
        with self._lock:
            self._db.close()
