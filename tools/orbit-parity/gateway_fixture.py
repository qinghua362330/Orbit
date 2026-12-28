"""Loopback-only launcher shared by the two disposable gateway tests."""

from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
from time import monotonic, sleep
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"


def environment(prefix=""):
    if sys.platform != "linux" or {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise SystemExit("Requires isolated Linux loopback")
    db = os.environ[prefix + "DATABASE_URL"]
    redis = os.environ[prefix + "REDIS_URL"]
    if not re.fullmatch(
        r"postgres(?:ql)?://\w+(?::[a-zA-Z0-9_-]+)?@127\.0\.0\.1:\d+/orbit_chain_[0-9a-f]{12}",
        db,
    ) or not re.fullmatch(r"redis://127\.0\.0\.1:\d+/\d{1,2}", redis):
        raise SystemExit(
            "Use dedicated loopback services and a new orbit_chain_<12 hex> database"
        )
    binary = Path(os.environ[prefix + "GATEWAY_BIN"]).resolve(strict=True)
    if not binary.is_file() or not __debug__:
        raise SystemExit("Requires kin-gateway and Python assertions")
    return db, redis, binary


def sql(db, query):
    # Do not put connection information in the process command line.
    url = urlsplit(db)
    result = subprocess.run(
        ["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", query],
        env=dict(
            os.environ,
            PGHOST=HOST,
            PGPORT=str(url.port),
            PGUSER=url.username,
            PGPASSWORD=url.password or "",
            PGDATABASE=url.path[1:],
        ),
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def stop_process(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=12)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)


def start(stack, home, db, redis, binary, **settings):
    assert sql(db, "SELECT count(*) FROM pg_tables WHERE schemaname='public'") == "0"
    with closing(socket.socket()) as sock:
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
    (home / "data/run").mkdir(parents=True)
    (home / "config").mkdir()
    for item in (ROOT / "config").glob("*.json"):
        if item.is_file() and not item.is_symlink():
            shutil.copyfile(item, home / "config" / item.name)
    # Same first-run settings as the Linux installer, in an empty test root.
    routing = home / "data/routing.json"
    shutil.copyfile(home / "config/routing.json", routing)
    routing.chmod(0o600)
    secret = secrets.token_hex(32)
    env = dict(
        PATH=os.environ["PATH"],
        HOME=str(home),
        HOST=HOST,
        PORT=str(port),
        DATABASE_URL=db,
        REDIS_URL=redis,
        REDIS_STATE_URL=redis,
        KIN_PROJECT_ROOT=str(home),
        KIN_ROUTING_FILE=str(routing),
        KIN_DATA_DIR=str(home / "data"),
        KIN_SCHEDULER_TOKEN=secrets.token_hex(20),
        VM2API_API_KEY_HASH_SECRET=secret,
        **settings,
    )
    child = subprocess.Popen(
        [binary],
        cwd=home,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )
    stack.callback(stop_process, child)
    end = monotonic() + 40
    while child.poll() is None and monotonic() < end:
        try:
            with closing(HTTPConnection(HOST, port, timeout=2)) as conn:
                conn.request("GET", "/health")
                with conn.getresponse() as response:
                    if response.status == 200:
                        break
        except OSError:
            pass
        sleep(0.2)
    else:
        raise RuntimeError(f"Isolated gateway failed to start (exit={child.poll()})")

    def seed(token):
        subprocess.run(
            ["node", str(ROOT / "tools/ci/route-ownership/seed.mjs")],
            env=dict(
                PATH=env["PATH"],
                HOME=str(home),
                DATABASE_URL=db,
                PROBE_KEY=token,
                PROBE_SECRET=secret,
            ),
            check=True,
        )

    return port, seed


def admin(port, *, password=None, token=None, path="/api/panel/routing", update=None):
    headers = {"Content-Type": "application/json", "Origin": f"http://{HOST}:{port}"}
    method, raw = "GET", None
    if password is not None:
        path, method = "/api/panel/login", "POST"
        raw = json.dumps({"username": "admin", "password": password})
    else:
        headers["Authorization"] = "Bearer " + token
        if update is not None:
            method, raw = "PUT", json.dumps(update)
    with closing(HTTPConnection(HOST, port, timeout=10)) as conn:
        conn.request(method, path, raw, headers)
        with conn.getresponse() as res:
            assert res.status == 200, (method, path, res.status)
            body = json.loads(res.read(2**20))
            assert body.get("ok") is not False, (method, path)
            data = body.get("data", body)
            return data["token"] if password is not None else data


def settings_roundtrip(port, token, observe=None):
    """Read applied values, change a queue in the disposable DB and read it back."""
    snapshots = []
    for capacity, wait_ms in [(50, 30000), (7, 15000), (50, 30000)]:
        if snapshots:
            admin(
                port,
                token=token,
                update={
                    "vendors": {
                        "anthropic": {
                            "scheduler": {
                                "queue_max": capacity,
                                "queue_timeout_ms": wait_ms,
                            }
                        }
                    }
                },
            )
        end = monotonic() + 15
        while True:
            routing = admin(port, token=token)
            cfg = routing.get("vendors", {}).get("anthropic", {}).get("scheduler", {})
            sample = [
                cfg.get(k)
                for k in (
                    "queue_max",
                    "queue_timeout_ms",
                    "strategy",
                    "max_account_switches",
                )
            ]
            if (
                routing.get("applied")
                and int(routing.get("routing_version") or 0) > 0
                and sample == [capacity, wait_ms, "balanced", 3]
                and (observe is None or observe(capacity, wait_ms))
            ):
                snapshots.append(sample)
                break
            assert monotonic() < end, ("queue readback", sample, routing.get("applied"))
            sleep(0.2)
    print("OK applied scheduler defaults, live update and restore", flush=True)
    return snapshots
