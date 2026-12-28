"""Bounded, model-free copies of the last usage report when a guest stops."""

import json
import math
import re
import time
from contextlib import closing
from http.client import HTTPConnection

COUNTERS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "total_tokens",
)
TOTALS = (*COUNTERS, "requests", "errors", "cancelled", "reused", "unknown_usage")
WINDOW_COUNTS = (*COUNTERS, "requests", "unknown_usage")
WINDOW_BASES = {"week": ("subscription", "rolling_7d"), "month": ("rolling_30d",)}
REPORTED_MODEL = re.compile(r"claude-[A-Za-z0-9_.-]{1,96}(?:\[1m\])?")
HISTORY_COUNTERS = (
    "total",
    "archived",
    "saved",
    "interrupted",
    "resumed",
    "waiting_tool",
    "errors",
)
# Overview also contains a bounded page of live sessions. Drop that page on read.
MAX_REPORT_BYTES = 512 * 1024
LABELS = {
    "request_id": r"req_[a-f0-9]{32}",
    "session": r"[a-f0-9-]{36}",
    "model": r"(?:haiku|deepseek-flash|(?:opus|sonnet|claude-[a-zA-Z0-9_.-]{1,96})(?:\[1m\])?)",
    "route": r"/v1/(?:messages|chat/completions|responses)",
    "status": r"ok|tool|cancelled|error",
}


# Match the panel's Shanghai (+8 hours) billing day on any worker timezone.
DAY_MS = 86_400_000
SHANGHAI_OFFSET_MS = 8 * 3_600_000


def midnight(now_ms=None):
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    return now_ms - (now_ms + SHANGHAI_OFFSET_MS) % DAY_MS


def number(value, *, optional=False):
    if optional and value is None:
        return None
    if (
        type(value) not in (int, float)
        or not 0 <= value < 2**63
        or not math.isfinite(value)
    ):
        raise ValueError("Invalid usage number")
    return value


def totals(raw):
    row = {k: number(raw[k]) for k in TOTALS}
    for k in ("p50_first_ms", "cache_hit_rate"):
        row[k] = number(raw[k], optional=True)
    return row


def detail(raw):
    row = {}
    for k, pattern in LABELS.items():
        if not isinstance(raw[k], str) or not re.fullmatch(pattern, raw[k]):
            raise ValueError("Invalid usage metadata")
        row[k] = raw[k]
    for k in ("unknown_usage", "reused"):
        if not isinstance(raw[k], bool):
            raise TypeError("Invalid usage flag")
        row[k] = raw[k]
    row["created_ms"] = number(raw["created_ms"])
    for k in (*COUNTERS, "first_ms", "elapsed_ms", "cache_hit_rate"):
        row[k] = number(raw[k], optional=True)
    return row


def _history(raw):
    # Older guests have no history. A malformed extension must not hide usage.
    if not isinstance(raw, dict) or type(raw.get("enabled")) is not bool:
        return None
    result = {"enabled": raw["enabled"]}
    for field in HISTORY_COUNTERS:
        count = raw.get(field)
        if type(count) is not int or not 0 <= count < 2**63:
            return None
        result[field] = count
    if result["interrupted"] + result["waiting_tool"] >= 2**63:
        return None
    return result


def _window_counts(raw):
    if not isinstance(raw, dict):
        return None
    counts = {}
    for key in WINDOW_COUNTS:
        value = raw.get(key)
        if type(value) is not int or not 0 <= value < 2**53:
            return None
        counts[key] = value
    if (
        counts["unknown_usage"] > counts["requests"]
        or (not counts["requests"] and counts["total_tokens"])
        or counts["total_tokens"]
        != sum(counts[key] for key in COUNTERS if key != "total_tokens")
    ):
        return None
    return counts


def _window_models(raw, totals):
    # Only complete, additive groupings are meaningful. Keep valid window
    # totals if an old or incompatible guest has no usable breakdown.
    if not isinstance(raw, list) or len(raw) > 10:
        return None
    rows = []
    seen = set()
    named = 0
    for item in raw:
        counts = _window_counts(item)
        if not counts or not counts["requests"] or "reported_model" not in item:
            return None
        kind = item.get("kind")
        name = item["reported_model"]
        if kind == "reported":
            named += 1
            if (
                named > 8
                or not isinstance(name, str)
                or not REPORTED_MODEL.fullmatch(name)
            ):
                return None
            label = name
        elif kind in ("unreported", "other") and name is None:
            label = kind
        else:
            return None
        if label in seen:
            return None
        seen.add(label)
        rows.append(dict(counts, kind=kind, reported_model=name))
    if any(sum(r[key] for r in rows) != totals[key] for key in WINDOW_COUNTS):
        return None
    return rows


def _windows(raw):
    if not isinstance(raw, dict):
        return {}
    result = {}
    for period, bases in WINDOW_BASES.items():
        row = raw.get(period)
        counts = _window_counts(row)
        if counts is None or row.get("basis") not in bases:
            continue
        start = row.get("since_ms")
        if type(start) is not int or not 0 <= start <= 8_640_000_000_000_000:
            continue
        window = dict(counts, since_ms=start, basis=row["basis"])
        models = _window_models(row.get("models"), counts)
        if models is not None:
            window["models"] = models
        result[period] = window
    return result


def clean(raw):
    # No session names, prompts, free-form errors, authentication or tool data.
    report = {
        "totals": totals(raw["totals"]),
        "today": totals(raw["today"]),
        "record_errors": number(raw["record_errors"]),
        "recent": [detail(r) for r in raw["recent"][:200]],
        "sessions": [],
        "snapshot_ms": number(raw["snapshot_ms"]),
    }
    history = _history(raw.get("history"))
    if history is not None:
        report["history"] = history
    windows = _windows(raw.get("windows"))
    if windows:
        report["windows"] = windows
    return report


def capture(port, key):
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
        return capture_response(conn, key)


def capture_response(conn, key):
    # Stamp the same instant used to select the day. A slow read that crosses
    # midnight must not label yesterday's totals as today's new usage.
    captured_ms = int(time.time() * 1000)
    conn.request(
        "GET",
        f"/v1/overview?limit=200&since_ms={midnight(captured_ms)}",
        headers={"x-api-key": key},
    )
    with conn.getresponse() as response:
        if response.status != 200:
            raise ValueError("Missing guest report")
        payload = response.read(MAX_REPORT_BYTES + 1)
        if len(payload) > MAX_REPORT_BYTES:
            raise ValueError("Oversized guest report")
        raw = json.loads(payload)
    raw["snapshot_ms"] = captured_ms
    return clean(raw)


def restore(raw):
    report = clean(raw)
    if "history" in report:
        # Capture precedes shutdown. The MCP connection cannot survive it.
        # Mirror the guest archive's recovery of interrupted tool calls.
        history = report["history"]
        history["interrupted"] += history["waiting_tool"]
        history["waiting_tool"] = 0
    start = midnight()
    if not start <= report["snapshot_ms"] < start + DAY_MS:
        report["today"] = {
            **dict.fromkeys(TOTALS, 0),
            "cache_hit_rate": None,
            "p50_first_ms": None,
        }
    return report
