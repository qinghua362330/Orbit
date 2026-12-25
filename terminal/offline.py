"""Bounded, model-free copies of the last usage report when a guest stops."""

import json
import math
import re
import time
from contextlib import closing
from datetime import datetime
from http.client import HTTPConnection

COUNTERS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "total_tokens",
)
TOTALS = (*COUNTERS, "requests", "errors", "cancelled", "reused", "unknown_usage")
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


def midnight():
    now = datetime.now()
    return int(
        now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0).timestamp()
        * 1000
    )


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
    return report


def capture(port, key):
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
        return capture_response(conn, key)


def capture_response(conn, key):
    conn.request(
        "GET",
        f"/v1/overview?limit=200&since_ms={midnight()}",
        headers={"x-api-key": key},
    )
    with conn.getresponse() as response:
        if response.status != 200:
            raise ValueError("Missing guest report")
        payload = response.read(MAX_REPORT_BYTES + 1)
        if len(payload) > MAX_REPORT_BYTES:
            raise ValueError("Oversized guest report")
        raw = json.loads(payload)
    raw["snapshot_ms"] = int(time.time() * 1000)
    return clean(raw)


def restore(raw):
    report = clean(raw)
    if "history" in report:
        # Capture precedes shutdown. The MCP connection cannot survive it.
        # Mirror the guest archive's recovery of interrupted tool calls.
        history = report["history"]
        history["interrupted"] += history["waiting_tool"]
        history["waiting_tool"] = 0
    if report["snapshot_ms"] < midnight():
        report["today"] = {
            **dict.fromkeys(TOTALS, 0),
            "cache_hit_rate": None,
            "p50_first_ms": None,
        }
    return report
