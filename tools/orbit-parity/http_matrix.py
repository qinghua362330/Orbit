"""Run the pinned public HTTP surface against two newly launched, offline gateways."""

from collections import Counter
from contextlib import ExitStack, closing
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
from threading import Event, Thread
from time import monotonic, sleep
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from gateway_fixture import HOST, ROOT, admin, environment, settings_roundtrip, start  # noqa: E402
from ws_fixture import COMMIT  # noqa: E402

sys.path.insert(0, str(ROOT / "tools/ci/route-ownership"))
import probe  # noqa: E402

# Compare the same inputs even after the fork adds new management routes.
MANIFESTS = {
    "contracts/routes.json": "f981c4c564454fa5d290c7db6a224f3b0c4d3fb58d320351a5d8fb8e3fe18225",
    "contracts/extensions/codex-batch.json": "52c11ae279b4e063ce91267ba51724c86c9b22d1cd01677102a5e21afbec31a0",
}


def entries():
    for file, digest in MANIFESTS.items():
        raw = (ROOT / file).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise SystemExit(f"Manifest differs from {COMMIT}: {file}")
        for row in json.loads(raw)["routes"]:
            for path in [row["path"], *row.get("aliases", [])]:
                yield row["method"], path


def field_types(value, path=""):
    """Describe structure down to scalar types without copying scalar values."""
    yield f"{path}:{type(value).__name__}"
    if isinstance(value, dict):
        for key, child in value.items():
            escaped = key.replace("~", "~0").replace("/", "~1")
            yield from field_types(child, path + "/" + escaped)
    elif isinstance(value, list):
        for child in value:
            yield from field_types(child, path + "[]")


def structure(value):
    if isinstance(value, dict):
        return {k: structure(v) for k, v in value.items()}
    if isinstance(value, list):
        return sorted({json.dumps(structure(x), sort_keys=True) for x in value})
    # JSON defines one number type. Keep int vs float representations in
    # field_types too (e.g. host disk percentage can change between samples).
    if type(value) in (int, float):
        return "number"
    return type(value).__name__


def layout(status, response, raw):
    """Compare wire shape and stable error classes. No values or dynamic response headers."""
    result = {"status": status, "mime": response.headers.get_content_type()}
    if raw:
        try:
            value = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            result["body"] = "non-json"
        else:
            result["body"] = type(value).__name__
            result["_types"] = sorted(set(field_types(value)))
            schema = json.dumps(structure(value), sort_keys=True).encode()
            result["structure_sha256"] = hashlib.sha256(schema).hexdigest()
            if isinstance(value, dict):
                result["fields"] = sorted(value)
                if "data" in value:
                    data = value["data"]
                    result["data"] = (
                        sorted(data) if isinstance(data, dict) else type(data).__name__
                    )
                if isinstance(value.get("error"), dict):
                    for part in ("type", "code"):
                        code = value["error"].get(part)
                        if re.fullmatch(r"[\w.-]{1,72}", str(code)):
                            result["error_" + part] = code
    return result


PRICING = "/api/panel/pricing"
PRICE_ERROR = "models.dev HTTP 503"
TEST_MODEL = "synthetic-parity-catalog-item"


def price_feed(stack):
    """Supply a deterministic recoverable outage on loopback only."""
    healthy = Event()

    class Feed(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/prices.json":
                self.send_error(404)
                return
            model = {
                "name": "Synthetic parity item",
                "limit": {"context": 8192},
                "cost": {"input": 1.25, "output": 2.5},
            }
            online = healthy.is_set()
            doc = {"anthropic": {"models": {TEST_MODEL: model}}} if online else {}
            blob = json.dumps(doc).encode()
            self.send_response(200 if online else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

        def log_message(self, *args):
            pass

    server = stack.enter_context(ThreadingHTTPServer((HOST, 0), Feed))
    thread = Thread(target=lambda: server.serve_forever(0.05), daemon=True)
    thread.start()
    stack.callback(thread.join)
    stack.callback(server.shutdown)
    return f"http://{HOST}:{server.server_port}/prices.json", healthy


def price_boot_state(raw):
    snapshot = json.loads(raw)["data"]["models_dev"]
    assert snapshot["fetched_at"] is None and snapshot["models"] == 0
    if snapshot["status"] == "never":
        assert snapshot["error"] is None
        return "never"
    assert snapshot["status"] == "error" and snapshot["error"] == PRICE_ERROR
    return "error"


def price_recovery(port, token, healthy, result):
    """Require a successful sync and ensure the next outage preserves the snapshot."""
    headers = {
        "Origin": f"http://{HOST}:{port}",
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
    }
    fetched = None
    recovered = None
    for phase_name, ready in (("recovered", True), ("outage", False)):
        if ready:
            healthy.set()
        else:
            healthy.clear()
        for method, path in (("POST", PRICING + "/sync"), ("GET", PRICING)):
            with closing(HTTPConnection(HOST, port, timeout=15)) as conn:
                conn.request(method, path, b"{}" if method == "POST" else None, headers)
                with conn.getresponse() as response:
                    assert response.status == 200
                    body = response.read(2**20)
                    doc = json.loads(body)
                    assert doc["ok"] is True
                    data = doc["data"]
                    snap = data["models_dev"]
                    assert snap["status"] == ("ok" if ready else "error")
                    assert snap["error"] == (None if ready else PRICE_ERROR)
                    if method == "POST":
                        assert snap["ok"] is ready
                        if ready:
                            fetched = snap["fetched_at"]
                            assert isinstance(fetched, str) and fetched
                            assert snap["models"] == 1
                    else:
                        assert snap["models"] == 1
                        rows = [
                            row for row in data["models"] if row["id"] == TEST_MODEL
                        ]
                        assert len(rows) == 1
                        row = rows[0]
                        assert row["context"] == 8192
                        assert row["models_dev"]["input"] == 1.25
                        assert row["models_dev"]["output"] == 2.5
                        if ready:
                            recovered = row
                        else:
                            assert recovered == row
                    assert fetched and snap["fetched_at"] == fetched
                    result[f"check {method} {path} {phase_name}"] = {
                        **layout(response.status, response, body),
                        "catalog": snap["status"],
                        "snapshot_retained": True,
                    }
    print(
        "Price feed recovered and retained its snapshot after the second outage",
        flush=True,
    )


BILLING_PAGES = ("/api/panel/dashboard", "/api/panel/usage")


def billing_counts(raw):
    data = json.loads(raw)["data"]["billing"]
    accounts = data["accounts"]
    assert isinstance(accounts, list)
    counts = {"accounts": len(accounts)}
    for key in (
        "requests",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
    ):
        values = [entry[key] for entry in accounts]
        assert all(type(n) is int and n >= 0 for n in values)
        counts[key] = sum(values)
    return counts


def check_ledger(port, token, result):
    # The original panel supports refresh=1 to bypass the two SWR caches.
    end = monotonic() + 30
    while True:
        left, right = samples = [
            panel(port, page + "?refresh=1", token=token) for page in BILLING_PAGES
        ]
        assert all(row["status"] == 200 for row in samples)
        if left["ledger"] == right["ledger"] and left["ledger"]["requests"] > 0:
            for page, sample in zip(BILLING_PAGES, samples, strict=True):
                result[f"check GET {page}?refresh=1 populated"] = sample
            print("Billing pages agree", left["ledger"], flush=True)
            return
        assert monotonic() < end, "Billing pages did not agree on a populated ledger"
        sleep(0.5)


def panel(port, path, *, token, check=False):
    headers = {"Origin": f"http://{HOST}:{port}", "Authorization": "Bearer " + token}
    # Only the two built-in diagnostics are allowed to touch the local
    # fixture. gateway_fixture.environment already requires loopback-only.
    if check:
        if path not in ("/api/panel/proxies/geo", "/api/panel/proxies/probe"):
            raise ValueError("Unexpected diagnostic")
        headers["Content-Type"] = "application/json"
    with closing(HTTPConnection(HOST, port, timeout=20)) as conn:
        conn.request(
            "POST" if check else "GET", path, b"{}" if check else None, headers
        )
        with conn.getresponse() as res:
            mime = res.headers.get_content_type()
            data = b"" if mime == "text/event-stream" else res.read(2**20)
            sample = layout(res.status, res, data)
            if path == PRICING and res.status == 200:
                sample["catalog"] = price_boot_state(data)
            if path.split("?", 1)[0] in BILLING_PAGES and res.status == 200:
                sample["ledger"] = billing_counts(data)
            return sample


# Compare the same stage on both gateways. A first login may use the
# environment before the bootstrap user exists. Probes and the dashboard
# aggregator commit independently. Keep the initial observation as evidence.
STAGES = {
    PRICING: ("/data/models_dev/error:str",),
    "/api/panel/users": ("/data/items[]/last_login_at:str",),
    "/api/panel/proxies": (
        "/data/proxies[]/geo:dict",
        "/data/proxies[]/last_probe_at:str",
        "/data/proxies[]/probe_sites[]/at:str",
    ),
    "/api/panel/database/metrics": (
        "/data/database/pg_dashboard_watermark/last_aggregated_at:str",
        "/data/database/pg_dashboard_watermark/last_aggregated_id:str",
    ),
}


def phase(path, sample):
    if sample["status"] != 200 or sample.get("body") != "dict":
        raise AssertionError(f"Unexpected response at {path}: {sample['status']}")
    fields = set(sample["_types"])
    missing = []
    for expected in STAGES[path]:
        name = expected.rsplit(":", 1)[0]
        if expected in fields and name + ":NoneType" not in fields:
            continue
        if name + ":NoneType" not in fields:
            raise AssertionError(f"Unexpected or absent field at {path}: {name}")
        missing.append(name)
    return missing


def settle_panel(port, token, password, result):
    start_time = monotonic()
    audit = {}
    for path in STAGES:
        before = result["admin GET " + path]
        audit[path] = {
            "initial_sha256": before["structure_sha256"],
            "initial_pending": phase(path, before),
        }
    # One fresh DB-backed login on both sides, even if the first was ready.
    token = admin(port, password=password)
    todo = dict.fromkeys(STAGES)
    while todo:
        for path in list(todo):
            sample = panel(port, path, token=token)
            missing = phase(path, sample)
            if missing:
                if monotonic() - start_time > 105:
                    raise AssertionError(f"Timed out waiting for {path}: {missing}")
                continue
            audit[path].update(
                settled_sha256=sample["structure_sha256"],
                elapsed_ms=round((monotonic() - start_time) * 1000, 1),
            )
            result["admin GET " + path] = sample
            del todo[path]
            print("Settled", path, audit[path]["elapsed_ms"], flush=True)
        if todo:
            sleep(0.65)
    return token, audit


def backup_schedule(port, token, *, enabled=None):
    """Observe and change the schedule through the public control plane."""
    path = "/api/panel/backups/config"
    headers = {
        "Origin": f"http://{HOST}:{port}",
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
    }
    method = "GET" if enabled is None else "PUT"
    raw = None if enabled is None else json.dumps({"enabled": enabled})
    with closing(HTTPConnection(HOST, port, timeout=12)) as conn:
        conn.request(method, path, raw, headers)
        with conn.getresponse() as res:
            body = res.read(65536)
            assert res.status == 200
            doc = json.loads(body)
            config = doc["config"]
            assert doc["ok"] is True and config["enabled"] is (enabled is not False)
            return {**layout(res.status, res, body), "config": config}


BACKUPS = "/api/panel/backups"


def backup_item(item, kind):
    assert item["status"] == "ok" and item["kind"] == kind
    assert item["db_bytes"] > 0 and item["includes"]["db"] is True
    ref = item["id"]
    assert re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", ref) and ref not in (".", "..")
    return ref


def check_download(conn, headers, item):
    conn.request("GET", f"{BACKUPS}/{item['id']}/download", headers=headers)
    with conn.getresponse() as res:
        assert (
            res.status == 200 and res.headers.get_content_type() == "application/gzip"
        )
        digest = hashlib.sha256()
        total = 0
        while block := res.read(256 * 1024):
            if total == 0:
                assert block.startswith(b"\x1f\x8b")
            digest.update(block)
            total += len(block)
            assert total <= 64 * 1024 * 1024
        assert 0 < total == item["size_bytes"] and digest.hexdigest() == item["sha256"]
        return {
            "status": res.status,
            "mime": res.headers.get_content_type(),
            "size_and_hash_verified": True,
        }


def scheduled_backup(port, token, result):
    """Let the leader's five-second boot check finish before pausing the schedule."""
    headers = {"Origin": f"http://{HOST}:{port}", "Authorization": "Bearer " + token}
    deadline = monotonic() + 75
    while True:
        with closing(HTTPConnection(HOST, port, timeout=60)) as conn:
            conn.request("GET", BACKUPS, headers=headers)
            with conn.getresponse() as res:
                data = res.read(1024 * 1024)
                assert res.status == 200
                state = json.loads(data)
                assert state["config"]["enabled"] is True
                items = state["items"]
                assert len(items) <= 1
                if items:
                    assert items[0]["kind"] == "scheduled"
                if items and items[0]["status"] != "running":
                    item = items[0]
                    ref = backup_item(item, "scheduled")
                    assert item["file_exists"] is True
                    result["check GET " + BACKUPS + " scheduled"] = layout(
                        res.status, res, data
                    )
            if items and items[0]["status"] != "running":
                result["check GET " + BACKUPS + "/:id/download scheduled"] = (
                    check_download(conn, headers, item)
                )
                print("Verified scheduled backup", flush=True)
                return ref
        assert monotonic() < deadline, "No successful scheduled backup"
        sleep(0.5)


def backup_checks(port, token, result, scheduled_id):
    """Verify the manual backup alongside exactly one scheduled backup."""
    headers = {
        "Origin": f"http://{HOST}:{port}",
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
    }
    with closing(HTTPConnection(HOST, port, timeout=60)) as conn:
        conn.request("POST", BACKUPS, b"{}", headers)
        with conn.getresponse() as res:
            data = res.read(1024 * 1024)
            summary = layout(res.status, res, data)
            assert res.status == 201, (res.status, summary.get("error_code"))
            item = json.loads(data)["item"]
            ref = backup_item(item, "manual")
            assert ref != scheduled_id
            result["check POST " + BACKUPS] = summary
        conn.request("GET", BACKUPS, headers=headers)
        with conn.getresponse() as res:
            data = res.read(1024 * 1024)
            assert res.status == 200
            state = json.loads(data)
            assert state["config"]["enabled"] is False
            items = state["items"]
            assert len(items) == 2
            assert all(row["file_exists"] is True for row in items)
            assert {row["id"]: row["kind"] for row in items} == {
                ref: "manual",
                scheduled_id: "scheduled",
            }
            result["check GET " + BACKUPS + " populated"] = layout(
                res.status, res, data
            )
        result["check GET " + BACKUPS + "/:id/download"] = check_download(
            conn, headers, item
        )


def collect(config, rows):
    with ExitStack() as stack:
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        password = secrets.token_hex(24)
        price_url, healthy = price_feed(stack)
        port, seed = start(
            stack,
            home,
            *config,
            # Cover the whole panel in one test pass, without counting the
            # default 60-request burst as dozens of successful comparisons.
            KIN_RATE_CAP="1024",
            VM2API_MODELS_DEV_URL=price_url,
            VM2API_ADMIN_USER="admin",
            VM2API_ADMIN_PASSWORD=password,
            VM2API_DB_SECRET=secrets.token_hex(32),
        )
        base = urlsplit(f"http://{HOST}:{port}")
        token = admin(port, password=password)
        result = {}
        scheduled_id = scheduled_backup(port, token, result)
        initial = backup_schedule(port, token)
        paused = backup_schedule(port, token, enabled=False)
        key = "sk-vm-" + secrets.token_hex(32)
        seed(key)
        result["check GET /api/panel/backups/config initial"] = initial
        result["check PUT /api/panel/backups/config pause"] = paused
        for page in BILLING_PAGES:
            assert ("GET", page) in rows
            sample = panel(port, page, token=token)
            assert sample["status"] == 200 and sample["ledger"]["accounts"] == 0
            result["admin GET " + page] = sample
        # Read the initial empty ledger before POST fixtures can enqueue writes.
        # Exercise the populated ledger separately after asynchronous settlement.
        for method, pattern in sorted(
            rows, key=lambda row: row != ("GET", "/v1/me/usage")
        ):
            path = probe.substitute("/" if pattern == "*" else pattern)
            # As in probe.py, a WS manifest entry receives an ordinary GET.
            name = f"{method} {pattern}"
            result["key " + name] = layout(
                *probe.request(base, key, "GET" if method == "WS" else method, path)
            )
        for method, pattern in rows:
            if (
                method == "GET"
                and pattern.startswith("/api/panel/")
                and pattern not in BILLING_PAGES
            ):
                path = probe.substitute(pattern)
                result["admin GET " + pattern] = panel(port, path, token=token)
        for path, data in (
            (
                "/v1/messages/count_tokens",
                {"messages": [{"role": "user", "content": "你好"}]},
            ),
            ("/v1/responses/input_tokens", {"input": "你好"}),
        ):
            with closing(HTTPConnection(HOST, port, timeout=6)) as conn:
                raw = json.dumps({"model": "sonnet", **data})
                conn.request(
                    "POST",
                    path,
                    raw,
                    {"x-api-key": key, "Content-Type": "application/json"},
                )
                with conn.getresponse() as response:
                    body = response.read()
                    assert response.status == 200
                    result["valid POST " + path] = {
                        **layout(response.status, response, body),
                        "input_tokens": json.loads(body)["input_tokens"],
                    }
        assert len([k for k in result if k.startswith("key ")]) == 652
        assert result["admin GET /api/panel/routing"]["status"] == 200
        end = monotonic() + 15
        while True:
            status, response, data = probe.request(base, key, "GET", "/v1/me/usage")
            assert status == 200
            if json.loads(data)["recent"]["items"]:
                result["scenario populated usage"] = layout(status, response, data)
                break
            assert monotonic() < end, "No settled usage"
            sleep(0.2)
        # Always trigger both on both gateways. Do not rely on a periodic
        # probe racing with cold startup. These calls cannot reach the public
        # Internet and test the diagnostic error path, not real proxy health.
        for path in ("/api/panel/proxies/probe", "/api/panel/proxies/geo"):
            diagnostic = panel(port, path, token=token, check=True)
            assert diagnostic["status"] == 200 and diagnostic["body"] == "dict"
            result["check POST " + path] = diagnostic
        token, audit = settle_panel(port, token, password, result)
        assert result["admin GET " + PRICING]["catalog"] == "error"
        check_ledger(port, token, result)
        price_recovery(port, token, healthy, result)
        result["scenario scheduler"] = {"snapshots": settings_roundtrip(port, token)}
        backup_checks(port, token, result, scheduled_id)
        restored = backup_schedule(port, token, enabled=True)
        assert restored["config"] == initial["config"]
        result["check PUT /api/panel/backups/config resume"] = restored
        print("Backup size and hash verified", flush=True)
        return result, audit


def main():
    upstream = environment("UPSTREAM_")
    orbit = environment()
    if any(a == b for a, b in zip(upstream, orbit, strict=True)):
        raise SystemExit("Use distinct databases, Redis DBs and executables")
    os.umask(0o077)
    keep = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ}
    os.environ.clear()
    os.environ.update(keep, LANG="C.UTF-8")
    rows = list(entries())
    output = Path(sys.argv[1])
    if output.exists():
        raise SystemExit("Choose a fresh report path")
    with upstream[2].open("rb") as old, orbit[2].open("rb") as new:
        digests = [hashlib.file_digest(f, "sha256").hexdigest() for f in (old, new)]
    assert digests[0] != digests[1]
    first, upstream_audit = collect(upstream, rows)
    second, orbit_audit = collect(orbit, rows)
    assert first.keys() == second.keys()
    type_changes = {}
    for case, row in first.items():
        a, b = set(row.pop("_types", ())), set(second[case].pop("_types", ()))
        if a != b:
            type_changes[case] = {
                "vm2api_only": sorted(a - b),
                "orbit_only": sorted(b - a),
            }
    changes = [k for k in first if first[k] != second[k]]
    report = {
        "stages": {"vm2api": upstream_audit, "orbit": orbit_audit},
        "type_changes": type_changes,
        "baseline": COMMIT,
        "binary_sha256": dict(zip(["vm2api", "orbit"], digests, strict=True)),
        "counts": Counter(k.split()[0] for k in first),
        "differences": changes,
        "rows": [
            {"case": k, "vm2api": v, "orbit": second[k]} for k, v in first.items()
        ],
    }
    with output.open("x", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(
        "HTTP comparison:",
        len(first),
        "probes each,",
        len(changes),
        "differences",
        flush=True,
    )
    for name in changes:
        print("DIFF", name)
    if changes:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
