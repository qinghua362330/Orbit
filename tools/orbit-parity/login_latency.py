"""Check whether a login blocks an unrelated model list on one I/O thread.

Only uses a newly initialized loopback-only fixture. One generated admin,
one synthetic API key, no model requests or pre-existing accounts.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gateway_fixture import HOST, admin, environment, sql, start  # noqa: E402


def measure(config):
    with ExitStack() as stack:
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        password = secrets.token_hex(24)
        key = "sk-vm-" + secrets.token_hex(32)
        port, seed = start(
            stack,
            home,
            *config,
            KIN_TOKIO_WORKER_THREADS="1",
            VM2API_ADMIN_USER="admin",
            VM2API_ADMIN_PASSWORD=password,
            VM2API_DB_SECRET=secrets.token_hex(32),
        )
        seed(key)
        deadline = monotonic() + 30
        while (
            sql(config[0], "SELECT count(*) FROM users WHERE username = 'admin'") != "1"
        ):
            if monotonic() > deadline:
                raise AssertionError("Temporary user was not initialized")
            sleep(0.2)
        # Exclude account creation and background bootstrap from the paired probes.
        admin(port, password=password)

        def sign_in():
            begin = monotonic()
            admin(port, password=password)
            return begin, monotonic()

        def read():
            begin = monotonic()
            with closing(HTTPConnection(HOST, port, timeout=15)) as conn:
                conn.request("GET", "/v1/models", headers={"x-api-key": key})
                with conn.getresponse() as res:
                    assert res.status == 200, res.status
                    assert "data" in json.loads(res.read(2**20))
            return begin, monotonic()

        pairs = []
        read()
        with ThreadPoolExecutor(max_workers=1) as pool:
            for _ in range(3):
                idle_start, idle_end = read()
                login = pool.submit(sign_in)
                sleep(0.05)
                start_time, end_time = read()
                first, last = login.result()
                pairs.append(
                    {
                        "idle_ms": round(1000 * (idle_end - idle_start), 2),
                        "login_ms": round(1000 * (last - first), 2),
                        "read_ms": round(1000 * (end_time - start_time), 2),
                        "read_during_login": first <= start_time < last,
                        "read_finished_before_login": end_time < last,
                    }
                )
        return pairs


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Pass a new report path")
    target = Path(sys.argv[1]).resolve()
    if target.exists():
        raise SystemExit("Choose a new report file")
    upstream, orbit = environment("UPSTREAM_"), environment()
    if any(a == b for a, b in zip(upstream, orbit, strict=True)):
        raise SystemExit("Use distinct databases, Redis DBs and executables")
    report = {"worker_threads": 1, "synthetic": True, "binary_sha256": {}, "rows": {}}
    os.umask(0o077)
    keep = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ}
    os.environ.clear()
    os.environ.update(keep, LANG="C.UTF-8")
    for name, config in (("vm2api", upstream), ("orbit", orbit)):
        with config[2].open("rb") as f:
            report["binary_sha256"][name] = hashlib.file_digest(f, "sha256").hexdigest()
        report["rows"][name] = measure(config)
        print(name, report["rows"][name], flush=True)
    with target.open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()
