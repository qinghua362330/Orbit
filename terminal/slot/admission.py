"""Local admission for an authenticated, single-owner native guest.

Only numbers from the applied scheduler are accepted. The caller already holds
the gateway claim lock and has matched any previous session/tool in this guest.
No network activity, model calls or account enumeration happen here.
"""

import json
import math
import secrets
import sqlite3
import time
from collections import deque

_TIERS = {
    "default",
    "pro",
    "max",
    "max_5x",
    "max_20x",
    "team",
    "team_premium",
    "enterprise",
}
_RANGES = {
    "turns": (1, 256),
    "sessions": (1, 20),
    "extra": (0, 20),
    "rpm": (0, 2**32 - 1),
    "daily": (0, 2**32 - 1),
    "hourly": (0, 2**32 - 1),
}
_BUSY = "No free terminal. Finish or cancel pending calls."
_QUOTA = "Subscription usage limit reached. Wait for the usage window to reset."
_NEW = "New sessions are paused by the subscription usage policy."
_RATE = "Subscription request rate limit reached. Try again later."
_DAY = "Daily new session limit reached."
_HOUR = "Hourly new session limit reached."


def _object(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("Duplicate admission field")
    return obj


def _ratio(n, high=1):
    return type(n) in (int, float) and 0 <= n <= high and math.isfinite(n)


def parse(values):
    if not values:
        return None
    raw = values[0]
    if (
        len(values) != 1
        or not 1 <= len(raw) <= 3072
        or not raw.isascii()
        or not raw.isprintable()
    ):
        raise ValueError("Invalid policy header")
    try:
        doc = json.loads(raw, object_pairs_hook=_object)
    except RecursionError as exc:
        raise ValueError("Invalid policy header") from exc
    if (
        type(doc) is not dict
        or doc.keys() != {"v", "day", "grace", "new", "stop", "tiers"}
        or type(doc["v"]) is not int
        or doc["v"] != 1
        or type(doc["day"]) is not int
        or not 0 <= doc["day"] < 2**32
        or not _ratio(doc["grace"], 0.10)
        or not _ratio(doc["new"])
        or not _ratio(doc["stop"])
        or type(doc["tiers"]) is not dict
        or doc["tiers"].keys() != _TIERS
    ):
        raise ValueError("Invalid admission policy")
    for row in doc["tiers"].values():
        if (
            type(row) is not dict
            or row.keys() != _RANGES.keys() | {"five", "week"}
            or not _ratio(row["five"])
            or not _ratio(row["week"])
            or any(
                type(row[k]) is not int or not lo <= row[k] <= hi
                for k, (lo, hi) in _RANGES.items()
            )
        ):
            raise ValueError("Invalid tier")
    return doc


def _tier(plan):
    if plan.get("status") != "ok":
        return "default"
    kind = plan.get("subscription_type")
    if kind == "max":
        return {
            "default_claude_max_20x": "max_20x",
            "default_claude_max_5x": "max_5x",
        }.get(plan.get("rate_limit_tier"), "max")
    if kind == "team" and plan.get("seat_tier") == "premium":
        return "team_premium"
    return kind if kind in ("pro", "team", "enterprise") else "default"


def _quota(policy, tier, usage, now, continuing):
    at = usage.get("checked_at_ms")
    if (
        usage.get("status") != "ok"
        or usage.get("stale", True)
        or type(at) is not int
        or not 0 <= now * 1000 - at < 300000
    ):
        return None
    stop_new = False
    for window, limit in (("five_hour", tier["five"]), ("seven_day", tier["week"])):
        item = usage.get(window)
        if not item or (item.get("resets_at") or math.inf) <= now:
            continue
        used = item["used_percentage"] / 100 + 1e-9
        if (limit and used >= min(1.0, limit + policy["grace"])) or (
            policy["stop"] and used >= policy["stop"]
        ):
            return _QUOTA
        if (limit and used >= limit) or (policy["new"] and used >= policy["new"]):
            stop_new = True
    return _NEW if stop_new and not continuing else None


def _record_new(server, day, tier, now):
    """Record only aggregate new-session counts, never a user or session ID.

    The guest owns a single subscription and an exclusive history lease. The
    private DB survives restarts. A disabled gate does no disk I/O at all.
    """
    if not tier["hourly"] and not tier["daily"]:
        return None
    db = getattr(getattr(server, "archive", None), "conn", None)
    if db is None:
        return "New session counter unavailable."
    try:
        db.execute(
            "CREATE TABLE IF NOT EXISTS admission_windows ("
            "second INTEGER NOT NULL, day INTEGER NOT NULL, n INTEGER NOT NULL,"
            "PRIMARY KEY(second,day)) WITHOUT ROWID"
        )
        daily, hourly = db.execute(
            "SELECT coalesce(sum(CASE WHEN day=? THEN n END),0),"
            "coalesce(sum(CASE WHEN second>? THEN n END),0) FROM admission_windows",
            (day, now - 3600),
        ).fetchone()
        if tier["daily"] and daily >= tier["daily"]:
            return _DAY
        if tier["hourly"] and hourly >= tier["hourly"]:
            return _HOUR
        # Keep the previous hour across midnight. Only counters belonging to
        # this feature are pruned, and only after both windows have elapsed.
        db.execute(
            "DELETE FROM admission_windows WHERE second<=? AND day<?",
            (now - 3600, day),
        )
        db.execute(
            "INSERT INTO admission_windows VALUES (?, ?, 1) "
            "ON CONFLICT(second,day) DO UPDATE SET n=n+1",
            (now, day),
        )
    except sqlite3.Error:
        return "New session counter unavailable."
    return None


class Dispatch:
    """One switch per managed guest. Access only under the session lock.

    The archive holds the sole writer lease. Persist the flag before exposing
    it, and generate a fresh revision on every boot so a stale panel cannot
    edit a replacement guest. Normal requests only read a boolean in memory.
    """

    def __init__(self, db):
        self._db = db
        db.execute(
            "CREATE TABLE IF NOT EXISTS native_dispatch ("
            "singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
            "enabled INTEGER NOT NULL CHECK(enabled IN (0,1)))"
        )
        row = db.execute("SELECT enabled FROM native_dispatch WHERE singleton=1").fetchone()
        self.enabled = row is None or row[0] == 1
        self.revision = secrets.randbelow(1 << 51) + 1

    def view(self):
        return {"enabled": self.enabled, "revision": self.revision}

    def update(self, data):
        if (
            not isinstance(data, dict)
            or data.keys() != {"enabled", "revision"}
            or type(data["enabled"]) is not bool
            or type(data["revision"]) is not int
            or not 0 < data["revision"] < 2**53
        ):
            raise ValueError("Invalid dispatch settings")
        if data["revision"] != self.revision:
            raise LookupError("Dispatch settings changed")
        self._db.execute(
            "INSERT INTO native_dispatch VALUES (1,?) "
            "ON CONFLICT(singleton) DO UPDATE SET enabled=excluded.enabled",
            (int(data["enabled"]),),
        )
        self.enabled = data["enabled"]
        self.revision += 1
        return self.view()


def new_limit(policy, snapshot, extra=False):
    tier = policy["tiers"][_tier(snapshot["plan"])]
    return min(
        snapshot["max_turns"],
        min(tier["turns"], tier["sessions"]) + (tier["extra"] if extra else 0),
    )


def admit(server, policy, snapshot, *, continuing, delivery, busy):
    # Only validated, live tools can take this branch. They release an existing
    # reservation. No client-provided booleans, labels or history decide this.
    if policy is None or delivery:
        return None
    row = policy["tiers"][_tier(snapshot["plan"])]
    if busy >= new_limit(policy, snapshot, continuing):
        return _BUSY
    now = time.time()
    reason = _quota(policy, row, snapshot["quota"], now, continuing)
    if reason:
        return reason
    tick = time.monotonic()
    rpm = getattr(server, "_admission_rpm", None)
    if rpm is None:
        server._admission_rpm = rpm = deque()
    while rpm and rpm[0] <= tick - 60:
        rpm.popleft()
    if row["rpm"] and len(rpm) >= row["rpm"]:
        return _RATE
    if not continuing:
        reason = _record_new(server, policy["day"], row, int(now))
        if reason:
            return reason
    rpm.append(tick)
    return None
