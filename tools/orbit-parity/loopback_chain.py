"""Exercise the real Linux gateway, worker, guest and CLI with a synthetic model.

Requires a disposable Linux network namespace containing only loopback, local
Postgres + Redis, and an empty test database. Never point at a deployed stack.
"""

from contextlib import ExitStack, closing
from http.client import HTTPConnection
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic, sleep
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gateway_fixture import (
    HOST,
    ROOT,
    admin,
    environment,
    settings_roundtrip,
    sql,
    start,
)  # noqa: E402


def start_worker(stack, home):
    sys.path[:0] = [str(ROOT / "terminal/slot"), str(ROOT / "terminal")]
    import fleet
    from gateway import start_gateway
    from mock_model import start_mock
    import worker
    from official import CLI_SHA, CLI_SIZE, CLI_VERSION

    if not shutil.which("claude"):
        raise SystemExit("Requires the pinned CLI")
    cli = Path(shutil.which("claude"))
    assert cli.stat().st_size == CLI_SIZE
    with cli.open("rb") as binary:
        assert hashlib.file_digest(binary, "sha256").hexdigest() == CLI_SHA
    print("OK pinned official CLI", CLI_VERSION, flush=True)

    registry = fleet.Fleet(home / "console")
    for index, mode in ((9, "native"), (10, "demo")):
        machine = registry.add(f"synthetic-{index}", mode, start=False, first=index)
        assert machine.spec["id"] == f"slot{index}"
        mock = start_mock()
        stack.callback(mock.server_close)
        stack.callback(mock.shutdown)
        guest = start_gateway(
            {machine.spec["key"]: "unused-synthetic"},
            port=0,
            tool_timeout=25,
            base_url=f"http://{HOST}:{mock.server_port}",
            history_dir=home / f"history-{index}",
        )
        # Enable native history matching as in test_recovery. Supplying base_url
        # normally selects the demo policy, which intentionally disallows rekey.
        # The CLI transport remains pinned to the synthetic loopback model.
        assert guest.base_url == f"http://{HOST}:{mock.server_port}"
        if mode == "native":
            guest.mode = guest.archive.mode = "live"
        stack.callback(guest.server_close)
        stack.callback(guest.shutdown)
        # Substitute only the VM boot and guest TCP endpoint. Use the worker's real
        # selectors, control-plane token, request forwarding and guest credentials.
        machine.port = guest.server_port
        machine.process = SimpleNamespace(poll=lambda: None)
        machine.state = "ready"
        machine.since = 1
        stack.callback(machine._close_guest_pool)
    server = worker.Server(registry)
    stack.callback(server.server_close)
    Thread(target=server.serve_forever, daemon=True).start()
    stack.callback(server.shutdown)
    return server


def launch(stack, home, worker, db, redis, binary):
    password = secrets.token_hex(24)
    port, seed = start(
        stack,
        home,
        db,
        redis,
        binary,
        VM2API_ADMIN_USER="admin",
        VM2API_ADMIN_PASSWORD=password,
        VM2API_DB_SECRET=secrets.token_hex(32),
        VM2API_TERMINAL_RUNTIME="linux-docker",
        VM2API_TERMINAL_PORT=str(worker.server_port),
        VM2API_TERMINAL_SECRET=worker.token,
    )
    invalid = "sk-orbit-test-" + secrets.token_hex(20)
    seed(invalid)
    assert (
        sql(
            db,
            "UPDATE api_keys SET id='key_terminal_slot8' "
            "WHERE id='route-ownership-probe' RETURNING id",
        )
        == "key_terminal_slot8"
    )
    rejected = client(port, invalid)("/v1/models", status=403)
    assert rejected["error"]["code"] == "terminal_scope_forbidden"
    print("OK unscoped key rejected", flush=True)
    keys = []
    for identity in ("key_terminal_slot9", "key_terminal_slot10"):
        key = "sk-vm-" + secrets.token_hex(32)
        seed(key)
        # Mirror terminal_input and the scoped representation in migration 061.
        assert (
            sql(
                db,
                f"UPDATE api_keys SET id='{identity}', "
                "access_mode='scoped', platforms='[]', pool_binding_mode='strict_pool', "
                "key='hmac:' || key_hash, key_hash='scope:' || key_hash, max_concurrency=1 "
                "WHERE id='route-ownership-probe' RETURNING id",
            )
            == identity
        )
        keys.append(key)
    token = admin(port, password=password)

    def observe(capacity, timeout):
        panel = admin(
            port,
            token=token,
            path="/api/panel/terminal-slots/slot9/v1/overview?limit=0",
        )
        public = client(port, keys[0])("/v1/runtime")
        return all(
            (
                row["queue"]["capacity"],
                row["queue"]["timeout_ms"],
                row["queue"]["limit"],
            )
            == (capacity, timeout, 1)
            for row in (panel, public)
        )

    settings_roundtrip(port, token, observe)
    print("OK scheduler receipt matches both panel and per-key runtime", flush=True)
    return port, *keys


def client(port, key):
    def call(path, body=None, *, status=200, label=None, bearer=False):
        headers = {
            "content-type": "application/json",
            "anthropic-version": "2023-06-01",
        }
        if label:
            headers["x-claude-code-session-id"] = label
        if bearer:
            headers["authorization"] = "Bearer " + key
        else:
            headers["x-api-key"] = key
        raw = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        with closing(HTTPConnection(HOST, port, timeout=40)) as conn:
            conn.request("GET" if raw is None else "POST", path, raw, headers)
            with conn.getresponse() as response:
                payload = response.read()
                if response.status != status:
                    # Report only bounded error classifications, no token or request data.
                    code = "non-json"
                    try:
                        error = json.loads(payload).get("error", {})
                        code = error.get("code") or error.get("type")
                    except (ValueError, AttributeError):
                        pass
                    raise AssertionError(
                        f"{path}: expected {status}, got {response.status} ({code})"
                    )
                if status == 409:
                    assert response.getheader("x-should-retry") == "false"
                if response.getheader("Content-Type", "").startswith(
                    "text/event-stream"
                ):
                    return [
                        json.loads(line[6:])
                        for line in payload.splitlines()
                        if line.startswith(b"data: {")
                    ]
                return json.loads(payload)

    return call


def exercise(call):
    from test_gateway import TOOL, assistant, result, text_of, user

    models = call("/v1/models")["data"]
    assert models and any(
        obj["id"] == "sonnet" or "sonnet" in obj["id"] for obj in models
    )
    print("OK models on the terminal key", flush=True)
    before = call("/v1/usage")["recent"]
    for prefix in ("", "/v1"):
        assert call(
            prefix + "/messages/count_tokens",
            {"model": "sonnet", "messages": [user("你好")]},
        ) == {"input_tokens": 10}
        assert call(
            prefix + "/responses/input_tokens", {"model": "sonnet", "input": "你好"}
        ) == {"input_tokens": 10, "object": "response.input_tokens"}
    assert call("/v1/usage")["recent"] == before
    print("OK both local token estimators and aliases, no model receipt", flush=True)
    base = {"model": "sonnet", "max_tokens": 512}
    history = [user("remember synthetic-817")]
    first = call("/messages", {**base, "messages": history}, bearer=True)
    assert "synthetic-817" in text_of(first)
    follow = call(
        "/v1/messages",
        {**base, "messages": [*history, assistant(first), user("history?")]},
    )
    assert "synthetic-817" in text_of(follow)
    stream = call(
        "/v1/messages", {**base, "stream": True, "messages": [user("流式 café")]}
    )
    assert stream[-1]["type"] == "message_stop"
    assert "流式 café" in "".join(e.get("delta", {}).get("text", "") for e in stream)
    print("OK Messages alias, bearer, history and SSE", flush=True)
    tools = {**base, "tools": [TOOL]}
    history = [user("lookup")]
    label = "synthetic-cli"
    initial = call("/v1/messages", {**tools, "messages": history}, label=label)
    (tool,) = initial["content"]
    assert (
        tool["type"] == "tool_use"
        and tool["name"] == TOOL["name"]
        and tool["input"] == {"id": "42"}
    )
    alias = "call_client_1"
    echo = assistant({"content": [{**tool, "id": alias}]})
    completed = [*history, echo, result(alias, "synthetic-receipt")]
    batch = {**tools, "messages": completed}
    call("/v1/messages", batch, label="different", status=409)
    reply = call("/v1/messages", batch, label=label)
    assert text_of(reply) == "result: synthetic-receipt"
    call("/v1/messages", batch, label=label, status=409)
    print(
        "OK Messages tool ID pairing, wrong label and duplicate rejection", flush=True
    )
    tool = {
        "type": "function",
        "name": TOOL["name"],
        "parameters": TOOL["input_schema"],
    }
    original = call(
        "/responses", {"model": "sonnet", "tools": [tool], "input": "lookup order 42"}
    )
    assert "tools" not in original and "tool_choice" not in original
    (invocation,) = original["output"]
    assert invocation["name"] == TOOL["name"]
    delta = {
        "model": "sonnet",
        "previous_response_id": original["id"],
        "input": [
            {
                "type": "function_call_output",
                "call_id": invocation["call_id"],
                "output": [
                    {"type": "input_text", "text": "first"},
                    {"type": "input_text", "text": "second"},
                ],
            }
        ],
    }
    next_response = call("/v1/responses", delta)
    assert next_response["output"][0]["content"][0]["text"] == "result: first\nsecond"
    assert next_response["tools"][0]["name"] == TOOL["name"]
    call("/v1/responses", delta, status=409)
    print(
        "OK Responses implicit catalog, multi-block output and duplicate rejection",
        flush=True,
    )
    chat = call("/chat/completions", {**base, "messages": [user("chat synthetic")]})
    assert chat["choices"][0]["message"]["content"] == "echo: chat synthetic"
    legacy = call("/completions", {**base, "prompt": "legacy synthetic"})
    assert "legacy synthetic" in legacy["choices"][0]["text"]
    print("OK Chat and legacy Completions", flush=True)
    invalid_cache = {
        **base,
        "messages": [user("bad-cache")],
        "system": [
            {"type": "text", "text": str(i), "cache_control": {"type": "ephemeral"}}
            for i in range(5)
        ],
    }
    call("/v1/messages", invalid_cache, status=400)
    assert call("/v1/me/quota")["object"] == "api_key_quota"
    end = monotonic() + 8
    while True:
        report = call("/v1/me/usage")
        assert report["object"] == "api_key_usage"
        if any(row["output_tokens"] > 0 for row in report["recent"]["items"]):
            break
        assert monotonic() < end, "No settled usage visible to the scoped key"
        sleep(0.25)
    print("OK malformed cache rejected, key quota and usage recorded", flush=True)


def websocket_turns(port, key):
    import websocket
    from test_gateway import TOOL

    call = client(port, key)
    before = call("/v1/usage?limit=100")["recent"]
    headers = {"Authorization": "Bearer " + key, "X-Conversation-ID": "ws-local"}
    with closing(
        websocket.create_connection(
            f"ws://{HOST}:{port}/v1/responses",
            header=headers,
            timeout=35,
            suppress_origin=True,
        )
    ) as ws:

        def turn(body, expected=200):
            ws.send(json.dumps({"type": "response.create", **body}))
            events = []
            for _ in range(300):
                frame = json.loads(ws.recv())
                kind = frame["type"]
                events.append(kind)
                if kind == "error":
                    assert frame.get("status") == expected != 200, (
                        frame.get("status"),
                        frame.get("error", {}).get("code"),
                    )
                    if expected == 409:
                        assert frame["headers"]["x-should-retry"] == "false"
                    return None
                if kind == "response.completed":
                    assert expected == 200 and events[0] == "response.created"
                    return frame["response"]
                assert kind not in ("response.failed", "response.incomplete")
            raise AssertionError("WebSocket turn did not complete")

        warm = turn({"model": "sonnet", "input": "warm", "generate": False})
        assert call("/v1/usage?limit=100")["recent"] == before
        tool = {
            "type": "function",
            "name": TOOL["name"],
            "parameters": TOOL["input_schema"],
        }
        start = turn(
            {"previous_response_id": warm["id"], "input": "history?", "tools": [tool]}
        )
        assert "warm" in start["output"][0]["content"][0]["text"]
        first = turn({"previous_response_id": start["id"], "input": "lookup"})
        (invocation,) = first["output"]
        assert invocation["name"] == TOOL["name"]

        def result(identity):
            return {
                "previous_response_id": first["id"],
                "input": [
                    {
                        "type": "function_call_output",
                        "call_id": identity,
                        "output": "socket-receipt",
                    }
                ],
            }

        turn(result("call_wrong"), 409)
        final = turn(result(invocation["call_id"]))
        assert final["output"][0]["content"][0]["text"] == "result: socket-receipt"
        again = turn({"previous_response_id": final["id"], "input": "again"})
        assert again["output"][0]["content"][0]["text"] == "echo: again"
        print(
            "OK WebSocket warmup, tool mismatch, correct return and continuation on one socket",
            flush=True,
        )


def native_turns(port, key):
    """Resume the same actual CLI project around a one-shot local tool."""
    import local_client

    assert local_client.runtime(port, key)["mode"] == "native"
    call = client(port, key)

    def recent():
        return {row["request_id"]: row for row in call("/v1/usage?limit=20")["recent"]}

    before = recent()
    with tempfile.TemporaryDirectory(prefix="vm2api-local-test-") as temp:
        root = Path(temp)
        project = root / "project"
        project.mkdir()
        value = "local-fixture-" + secrets.token_hex(16)
        (root / "fixture").write_text(value)
        tool = {
            "type": "stdio",
            "command": sys.executable,
            "args": ["-I", "-B", str(ROOT / "terminal/probe_mcp.py"), str(root)],
        }
        env = local_client.client_env(
            port,
            key,
            {
                "HOME": temp,
                "CLAUDE_CONFIG_DIR": str(root / "config"),
                "TMPDIR": temp,
                "LANG": "C.UTF-8",
                "PATH": "/usr/bin:/bin",
                "DISABLE_AUTOUPDATER": "1",
            },
        )
        cmd = [
            shutil.which("claude"),
            "-p",
            "--model",
            "sonnet",
            "--setting-sources",
            "project",
            "--permission-mode",
            "dontAsk",
            "--tools",
            "",
            "--output-format",
            "json",
            "--max-turns",
            "3",
            "--strict-mcp-config",
            "--mcp-config",
            json.dumps({"mcpServers": {"slotdemo": tool}}),
            "--allowedTools",
            "mcp__slotdemo__lookup",
        ]
        session = None

        def send(prompt):
            nonlocal session
            args = [*cmd, "--resume", session] if session else cmd
            proc = subprocess.run(
                args,
                cwd=project,
                input=prompt,
                env=env,
                text=True,
                capture_output=True,
                timeout=75,
            )
            if proc.returncode:
                # Deliberately do not print the transcript or command line.
                status = re.search(r"\b(?:4\d\d|5\d\d)\b", proc.stdout)
                raise AssertionError(
                    "Client CLI failed: "
                    + (status[0] if status else str(proc.returncode))
                )
            reply = json.loads(proc.stdout)
            assert not reply["is_error"]
            if session:
                assert session == reply["session_id"]
            session = reply["session_id"]
            return reply["result"]

        marker = "remember-" + secrets.token_hex(8)
        assert marker in send(marker)
        assert (
            send("slot-local-probe lookup order 42 using mcp__slotdemo__lookup.")
            == "result: " + value
        )
        assert marker in send("history?")
        assert (root / "called").is_file() and not (root / "repeated").exists()
        turns = [r for i, r in recent().items() if i not in before]
        kinds = [r["history_mode"] for r in reversed(turns)]
        print(
            "Native guest history modes:",
            kinds,
            "unique sessions:",
            len({r["session"] for r in turns}),
            flush=True,
        )
        assert kinds == ["new", "warm", "tool", "warm"]
        assert len({r["session"] for r in turns}) == 1
        assert [r["status"] for r in reversed(turns)] == ["ok", "tool", "ok", "ok"]

        print(
            "OK native history, official CLI --resume twice with one local MCP result",
            flush=True,
        )


def main():
    db, redis, binary = environment()
    os.umask(0o077)
    with ExitStack() as stack:
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        keep = {
            k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ
        }
        os.environ.clear()
        os.environ.update(keep, LANG="C.UTF-8", HOME=str(home), TMPDIR=str(home))
        os.chdir(home)
        worker = start_worker(stack, home)
        port, key, demo_key = launch(stack, home, worker, db, redis, binary)
        exercise(client(port, key))
        native_turns(port, key)
        websocket_turns(port, key)
        import local_client

        assert client(port, demo_key)("/v1/me/usage")["recent"]["items"] == []
        local_client.probe(shutil.which("claude"), port, demo_key)
        print(
            "OK official CLI client, temporary Skill, exactly-once local MCP, two CLI processes and key isolation",
            flush=True,
        )


if __name__ == "__main__":
    main()
