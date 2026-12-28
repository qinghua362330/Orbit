"""Run the published dispatch tests in a disposable loopback namespace with synthetic SSE."""

import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
TEST = "e2e_gateway::request_quota::dispatch::"
MODES = {
    "base": "dispatch_bench",
    "split": "dual::two_gateways",
    "shared": "dual::two_gateways",
}


def test_environment():
    if (
        not __debug__
        or sys.platform != "linux"
        or {n for _, n in socket.if_nameindex()} != {"lo"}
    ):
        raise SystemExit(
            "Use Linux with assertions, a disposable network and loopback only"
        )
    binary = Path(os.environ["DISPATCH_TEST_BIN"]).resolve(strict=True)
    if not re.fullmatch(r"e2e_gateway_integration-[a-f0-9]{16}", binary.name):
        raise SystemExit("Provide a built e2e_gateway_integration test executable")
    db = os.environ["VM2API_TEST_PG_URL"]
    if not re.fullmatch(
        r"postgresql://postgres@127\.0\.0\.1:\d+/orbit_dispatch_[a-f0-9]{12}", db
    ):
        raise SystemExit("Use a temporary PostgreSQL database on loopback")
    env = {
        "PATH": os.environ["PATH"],
        "RUST_TEST_THREADS": "1",
        "VM2API_TEST_PG_URL": db,
    }
    if "LD_LIBRARY_PATH" in os.environ:
        env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
    ports = set()
    for name in ("VM2API_TEST_REDIS_URL", "VM2API_TEST_REDIS_STATE_URL"):
        match = re.fullmatch(r"redis://127\.0\.0\.1:(\d+)/0", os.environ[name])
        if not match or match[1] in ports:
            raise SystemExit("Use two distinct Redis instances on loopback")
        ports.add(match[1])
        env[name] = os.environ[name]
        count = subprocess.check_output(
            ["redis-cli", "-h", "127.0.0.1", "-p", match[1], "--raw", "DBSIZE"], env=env
        )
        if count.strip() != b"0":
            raise SystemExit("Use empty Redis databases")
    schemas = subprocess.check_output(
        [
            "psql",
            "-XAtq",
            db,
            "-c",
            "SELECT count(*) FROM pg_namespace WHERE nspname NOT IN ('public', 'information_schema') "
            "AND nspname NOT LIKE 'pg_%' OR nspname = 'public' AND EXISTS "
            "(SELECT 1 FROM pg_class WHERE relnamespace = pg_namespace.oid)",
        ],
        env=env,
    )
    if schemas.strip() != b"0":
        raise SystemExit("Use an empty PostgreSQL database")
    return binary, env


def summarize(mode, output):
    values = [
        json.loads(s.partition("DISPATCH ")[2])
        for s in output.splitlines()
        if "DISPATCH {" in s
    ]
    assert "test result: ok. 1 passed; 0 failed" in output and len(values) == 1, mode
    data = values[0]
    rows = data["rows"]
    assert data["mode"] == mode and len(rows) == 84
    for field in ("id", "ingress_id"):
        assert len({r[field] for r in rows}) == len(rows)
    for row in rows:
        assert 0 <= row["wire"] <= row["upstream_eof"] <= row["end"]
        if row["stream"]:
            assert row["wire"] <= row["token"] <= row["end"]
    assert any(r["stream"] for r in rows) and not all(r["stream"] for r in rows)
    key = data["billing"]["key"]
    assert key["requests"] == key["quota_requests_used"] == 114
    # These are snapshots AFTER Rust has reconciled the ledger and checked
    # there are no outstanding holds, usage gaps or orphaned execution leases.
    usage = data["billing"]["usage"]
    assert usage["api_key_id"] == key["id"]
    assert usage["total_logs"] == usage["ok_logs"] == 114
    assert usage["sum_tokens_in"] == key["tokens_in"] == 1140
    assert usage["sum_tokens_out"] == key["tokens_out"] == 342
    assert key["quota_used"] > 0 and math.isclose(
        key["quota_used"], usage["sum_cost"], rel_tol=1e-12
    )
    initial = None
    if mode != "base":
        # The two-gateway test samples these BEFORE asynchronous settlement.
        assert len(data["missing"]) == 3
        assert all(0 <= n <= 114 for n in (data["holds"], *data["missing"]))
        initial = {"holds": data["holds"], "missing": data["missing"]}
        assert len({r["lease_id"] for r in rows}) == len(rows)
    if mode == "shared":
        assert sum(x[0] for x in data["releases"]) == len(rows)
        assert all(r["wins"] == 1 for r in rows)
    return {
        "mode": mode,
        "warmup": 30,
        "measured": len(rows),
        "streaming": sum(r["stream"] for r in rows),
        "at_last_response": initial,
        "settlement_wait_us": data["drain"],
        "settled": {
            "requests": key["requests"],
            "usage_rows": usage["ok_logs"],
            "input": key["tokens_in"],
            "output": key["tokens_out"],
        },
        "unique_ingress": len(rows),
        "synthetic_echo": True,
    }


def main():
    binary, env = test_environment()
    sys.path.insert(0, str(ROOT / "terminal/slot"))
    from mock_model import start_mock

    server = start_mock()
    try:
        for mode, test in MODES.items():
            with tempfile.TemporaryDirectory() as home:
                result = subprocess.run(
                    [binary, "--exact", TEST + test, "--ignored", "--nocapture"],
                    timeout=90,
                    cwd=ROOT / "crates/gateway/gateway-bin",
                    env=dict(
                        env,
                        HOME=home,
                        DISPATCH_MODE=mode,
                        DISPATCH_INTERVAL_MS="100",
                        DISPATCH_REPLAY_PORT=str(server.server_port),
                    ),
                    stdout=subprocess.PIPE,
                    text=True,
                    check=True,
                )
                print(json.dumps(summarize(mode, result.stdout)), flush=True)
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
