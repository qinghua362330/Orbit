"""Exercise concurrent settings updates on one disposable panel user."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gateway_fixture import HOST, admin, environment, start  # noqa: E402


def exercise(config):
    with ExitStack() as stack:
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        password = secrets.token_hex(24)
        port, _ = start(
            stack,
            home,
            *config,
            KIN_TOKIO_WORKER_THREADS="2",
            VM2API_ADMIN_USER="admin",
            VM2API_ADMIN_PASSWORD=password,
            VM2API_DB_SECRET=secrets.token_hex(32),
        )
        actor = admin(port, password=password)
        name = "local-check"

        def action(method, path, body, *, authenticated=True):
            headers = {
                "Origin": f"http://{HOST}:{port}",
                "Content-Type": "application/json",
            }
            if authenticated:
                headers["Authorization"] = "Bearer " + actor
            with closing(HTTPConnection(HOST, port, timeout=20)) as conn:
                conn.request(method, "/api/panel/" + path, json.dumps(body), headers)
                with conn.getresponse() as res:
                    return res.status, json.loads(res.read(2**20))

        status, doc = action(
            "POST",
            "users",
            {
                "username": name,
                "password": secrets.token_hex(24),
                "role": "user",
                "concurrency": 1,
                "vm_create_quota": 1,
            },
        )
        assert status == 201 and doc["ok"] is True, status
        uid = doc["data"]["item"]["id"]
        assert re.fullmatch(r"[a-zA-Z0-9_-]+", uid)
        target = f"users/{uid}"

        def update(body):
            begin = monotonic()
            code, result = action("PATCH", target, body)
            end = monotonic()
            if code == 409:
                assert result["error"]["code"] == "user_changed"
            else:
                assert code == 200 and result["ok"] is True, code
            return code, begin, end

        def check_settings(concurrency=3, quota=4):
            data = admin(port, token=actor, path="/api/panel/users")
            rows = [v for v in data["items"] if v["id"] == uid]
            assert len(rows) == 1
            user = rows[0]
            assert user["role"] == "user" and user["enabled"]
            assert "password_hash" not in user
            assert (
                user["concurrency"] == concurrency and user["vm_create_quota"] == quota
            ), (
                "Temporary settings differ",
                user["concurrency"],
                user["vm_create_quota"],
            )
            return bool(user.get("last_login_at"))

        # First prove the two settings can be changed and read independently.
        assert update({"concurrency": 2, "vm_create_quota": 2})[0] == 200
        check_settings(2, 2)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(update, {"password": secrets.token_hex(24)})
            sleep(0.05)
            second, t2, t3 = update({"concurrency": 3, "vm_create_quota": 4})
            first, t1, t4 = pending.result()
        print("Parallel panel edits", first, second, t1 < t2 < t3 < t4, flush=True)
        assert second == 200
        # A write from an older snapshot cannot silently replace a later edit.
        check_settings()
        fresh = secrets.token_hex(24)
        assert update({"password": fresh})[0] == 200
        status, signed = action(
            "POST", "login", {"username": name, "password": fresh}, authenticated=False
        )
        assert status == 200 and signed["token"], status
        assert check_settings()
        return {
            "first_update": first,
            "second_update": second,
            "second_completed_during_first": t1 < t2 < t3 < t4,
            "settings_preserved": True,
            "fresh_edit_and_login": True,
            "last_login_recorded": True,
        }


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Pass a new report path")
    target = Path(sys.argv[1]).resolve()
    if target.exists():
        raise SystemExit("Choose a new report file")
    config = environment()
    os.umask(0o077)
    keep = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ}
    os.environ.clear()
    os.environ.update(keep, LANG="C.UTF-8")
    with config[2].open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    summary = {"binary_sha256": digest, "synthetic": True, **exercise(config)}
    with target.open("x", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)
        f.write("\n")
    print(summary, flush=True)


if __name__ == "__main__":
    main()
