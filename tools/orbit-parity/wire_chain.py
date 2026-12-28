"""Compare successful synthetic API calls on upstream, Orbit and a native Orbit guest.

Only disposable loopback services are accepted. No real providers, secrets, tool
execution or user data. The report contains digests and counts, never responses.
"""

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
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from gateway_fixture import HOST, ROOT, admin, environment, start  # noqa: E402
from loopback_chain import launch, start_worker  # noqa: E402
from ws_fixture import COMMIT  # noqa: E402

sys.path.insert(0, str(ROOT / "terminal/slot"))
import mock_model  # noqa: E402

MODEL = "claude-sonnet-5-6"
NAME = "mcp__slot__lookup"
SCHEMA = {
    "type": "object",
    "properties": {"id": {"type": "string"}},
    "required": ["id"],
}
FUNCTION = {"name": NAME, "description": "Look up number", "parameters": SCHEMA}
BASE = {"model": MODEL, "max_tokens": 128}


def digest(obj):
    return hashlib.sha256(
        json.dumps(
            obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def call(port, key, method, path, data=None, *, panel=False, bearer=False, label=None):
    headers = {"Content-Type": "application/json"}
    if panel:
        headers["Origin"] = f"http://{HOST}:{port}"
    else:
        headers["anthropic-version"] = "2023-06-01"
    if label:
        headers["x-claude-code-session-id"] = label
    if bearer or panel:
        headers["Authorization"] = "Bearer " + key
    else:
        headers["x-api-key"] = key
    with closing(HTTPConnection(HOST, port, timeout=35)) as conn:
        raw = None if data is None else json.dumps(data, ensure_ascii=False).encode()
        conn.request(method, path, raw, headers)
        with conn.getresponse() as response:
            raw = response.read()
            code = response.status
            mime = response.headers.get_content_type()
    if not 200 <= code < 300:
        category = "unknown"
        try:
            error = json.loads(raw).get("error", {})
            category = error.get("code") or error.get("type")
        except (AttributeError, ValueError):
            pass
        if not isinstance(category, str) or not category.replace("_", "").isalnum():
            category = "unknown"
        raise AssertionError((method, path, code, mime, category[:64]))
    if mime == "text/event-stream":
        rows = [
            s.partition(b":")[2].strip()
            for s in raw.splitlines()
            if s.startswith(b"data:")
        ]
        assert rows and b"[DONE]" not in rows[:-1]
        done = rows[-1] == b"[DONE]"
        frames = [json.loads(s) for s in (rows[:-1] if done else rows)]
        return code, mime, {"frames": frames, "done": done}
    assert mime == "application/json"
    return code, mime, json.loads(raw)


def standard(config, *, reference=False, activation_only=False):
    with ExitStack() as stack:
        mock = mock_model.start_mock()
        stack.callback(mock.server_close)
        stack.callback(mock.shutdown)
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        password = secrets.token_hex(24)
        port, _ = start(
            stack,
            home,
            *config,
            KIN_RATE_CAP="1024",
            VM2API_ADMIN_USER="admin",
            VM2API_ADMIN_PASSWORD=password,
            VM2API_DB_SECRET=secrets.token_hex(32),
        )
        sign_in = monotonic()
        token = admin(port, password=password)
        timings = {"panel_login_ms": round((monotonic() - sign_in) * 1000, 2)}

        def create(path, body):
            begin = monotonic()
            code, _, reply = call(
                port, token, "POST", "/api/panel/" + path, body, panel=True
            )
            timings[path.replace("-", "_") + "_ms"] = round(
                (monotonic() - begin) * 1000, 2
            )
            assert code == 201 and reply.get("ok") is not False
            return reply.get("data", reply)

        started = monotonic()
        ep = create(
            "api-endpoints",
            {
                "name": "Synthetic endpoint",
                "kind": "custom",
                "protocol": "anthropic",
                "body_policy": "caller",
                "risk_review_enabled": False,
                "base_url": f"http://{HOST}:{mock.server_port}",
                "api_key_entries": [{"api_key": "synthetic-only"}],
            },
        )["item"]
        assert not ep["disabled"] and ep["protocol"] == "anthropic"
        created = create(
            "pools",
            {
                "name": "Test pool",
                "slug": "arbitrary-local",
                "provider_scope": "anthropic",
                "system_prompt_mode": "passthrough",
                "prompt_mask_mode": "off",
                "members": [
                    {
                        "node_type": "api_endpoint",
                        "node_id": ep["id"],
                        "enabled": True,
                        "member_role": "active",
                        "member_order": 0,
                    }
                ],
            },
        )
        pending = any(
            w["code"] == "pool_activation_pending" for w in created.get("warnings", [])
        )
        pool = created["pool"]
        binding = {
            "name": "Synthetic caller",
            "access_mode": "scoped",
            "platforms": [],
            "allowed_pool_ids": [pool["id"]],
            "default_pool_id": pool["id"],
            "owner_id": None,
        }
        item = create("api-keys", binding)["item"]
        assert item["access_mode"] == "scoped" and item["default_pool_id"] == pool["id"]
        key = item["key"]
        assert key.startswith("sk-")
        # A freshly created pool can be absent from the reference snapshot.
        # Count each failed model read. Never retry an inference or Orbit read.
        issued = monotonic()
        deferred = 0
        while True:
            try:
                code, _, models = call(port, key, "GET", "/v1/models")
                assert code == 200 and models.get("data")
                break
            except AssertionError as exc:
                if (
                    not reference
                    or "pool_forbidden" not in str(exc)
                    or monotonic() - issued > 5
                ):
                    raise
                deferred += 1
                sleep(0.02)
        seen = monotonic()
        activation = {
            **timings,
            "pending": pending,
            "delayed_model_reads": deferred,
            "key_to_models_ms": round((seen - issued) * 1000, 2),
            "endpoint_to_models_ms": round((seen - started) * 1000, 2),
        }
        print("Activation", json.dumps(activation), flush=True)
        assert not pending, "Pool exists but scheduler did not acknowledge it in time"
        if activation_only:
            return {}, activation
        return exercise(port, key, native=False), activation


def native(config):
    with ExitStack() as stack:
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        worker = start_worker(stack, home)
        port, key, _ = launch(stack, home, worker, *config)
        return exercise(port, key, native=True)


def normalize(payload, request, native):
    identifiers = {}
    annotations = 0

    def visit(value, *, argument=False):
        nonlocal annotations
        if isinstance(value, list):
            return [visit(v, argument=argument) for v in value]
        if not isinstance(value, dict):
            return value
        out = {}
        for key in sorted(value):
            raw = value[key]
            # The guest retains the caller-visible catalog on Responses.
            # It must exactly match the test declaration if present.
            if (
                value.get("object") == "response"
                and native
                and "tools" in request
                and key in {"tools", "tool_choice"}
            ):
                assert raw == request[key], key
                annotations += 1
                continue
            if not argument and key in {"id", "item_id", "call_id", "response_id"}:
                assert isinstance(raw, str) and raw
                out[key] = identifiers.setdefault(raw, len(identifiers))
            elif not argument and key in {"created", "created_at"}:
                assert isinstance(raw, int) and raw > 0
                out[key] = "timestamp"
            else:
                out[key] = visit(raw, argument=argument or key == "input")
        return out

    normalized = visit(payload)
    if native and request.get("tools") and "input" in request:
        assert annotations >= 2
    return digest(normalized), annotations


def decode(kind, value, stream):
    if not stream:
        return value
    frames = value["frames"]
    assert value["done"] == (kind in ("chat/completions", "completions"))
    if kind == "responses":
        assert [e["sequence_number"] for e in frames] == list(range(len(frames)))
        assert (
            frames[0]["type"] == "response.created"
            and frames[-1]["type"] == "response.completed"
        )
        response = frames[-1]["response"]
        assert frames[0]["response"]["id"] == response["id"]
        for i, item in enumerate(response["output"]):
            done = [
                e
                for e in frames
                if e["type"] == "response.output_item.done" and e["output_index"] == i
            ]
            assert len(done) == 1 and done[0]["item"] == item
            fragments = "".join(
                e["delta"]
                for e in frames
                if e.get("item_id") == item["id"]
                and e["type"]
                in (
                    "response.output_text.delta",
                    "response.function_call_arguments.delta",
                )
            )
            assert fragments == (
                item["arguments"]
                if item["type"] == "function_call"
                else item["content"][0]["text"]
            )
        return response
    if kind == "messages":
        assert (
            frames[0]["type"] == "message_start"
            and frames[-1]["type"] == "message_stop"
        )
        parts = []
        for e in frames:
            if e["type"] == "content_block_start":
                assert len(parts) == e["index"]
                parts.append(dict(e["content_block"]))
            if e["type"] == "content_block_delta":
                part = parts[e["index"]]
                delta = e["delta"]
                if delta["type"] == "input_json_delta":
                    part["raw"] = part.get("raw", "") + delta["partial_json"]
                else:
                    part["text"] += delta["text"]
        for part in parts:
            if part["type"] == "tool_use":
                part["input"] = json.loads(part.pop("raw"))
        return {"content": parts}
    assert len({e["id"] for e in frames}) == 1
    assert frames[-1]["usage"]["total_tokens"] == 13
    assert sum("usage" in e for e in frames) == 1
    if kind == "completions":
        return {"choices": [{"text": "".join(e["choices"][0]["text"] for e in frames)}]}
    assert frames[-1]["choices"] == []
    text = ""
    calls = []
    for e in frames[:-1]:
        delta = e["choices"][0]["delta"]
        text += delta.get("content", "")
        for fragment in delta.get("tool_calls", []):
            index = fragment["index"]
            if "id" in fragment:
                assert index == len(calls)
                calls.append(
                    {
                        "id": fragment["id"],
                        "type": "function",
                        "function": {
                            "name": fragment["function"]["name"],
                            "arguments": "",
                        },
                    }
                )
            calls[index]["function"]["arguments"] += fragment["function"].get(
                "arguments", ""
            )
    message = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = calls
    return {"choices": [{"message": message}]}


def text(kind, reply):
    if kind == "messages":
        return reply["content"][0]["text"]
    if kind == "responses":
        return reply["output"][0]["content"][0]["text"]
    if kind == "chat/completions":
        return reply["choices"][0]["message"]["content"]
    return reply["choices"][0]["text"]


def tool_sequence(post, kind, prompt, *, stream, reverse):
    batch = prompt == "lookup batch"
    first = {"role": "user", "content": prompt}
    if kind == "messages":
        req = {
            "messages": [first],
            "tools": [
                {"name": NAME, "description": "Look up number", "input_schema": SCHEMA}
            ],
            "tool_choice": {"type": "any"},
        }
    elif kind == "chat/completions":
        req = {
            "messages": [first],
            "tools": [{"type": "function", "function": FUNCTION}],
            "tool_choice": "required",
        }
    else:
        req = {
            "input": prompt,
            "tools": [{"type": "function", **FUNCTION}],
            "tool_choice": "required",
        }
    task = "reversed" if reverse else ("batch" if batch else "single")
    reply = post(kind, task, req, stream)
    if batch:
        assert "中间说明" in json.dumps(reply, ensure_ascii=False)
    if kind == "messages":
        blocks = reply["content"]
        calls = [
            (b["id"], b["name"], b["input"]) for b in blocks if b["type"] == "tool_use"
        ]
    elif kind == "chat/completions":
        message = reply["choices"][0]["message"]
        calls = [
            (f["id"], f["function"]["name"], json.loads(f["function"]["arguments"]))
            for f in message["tool_calls"]
        ]
    else:
        calls = [
            (f["call_id"], f["name"], json.loads(f["arguments"]))
            for f in reply["output"]
            if f["type"] == "function_call"
        ]
    assert [a for _, _, a in calls] == (
        [{"id": "42"}, {"id": "43"}] if batch else [{"id": "42"}]
    )
    assert len(set(k for k, _, _ in calls)) == len(calls) and all(
        n == NAME for _, n, _ in calls
    )
    # Submit both permutations without changing the result associated with an ID.
    results = [(k, "receipt-" + args["id"]) for k, _, args in calls]
    if reverse:
        results.reverse()
    if kind == "messages":
        req = {
            **req,
            "tool_choice": {"type": "auto"},
            "messages": [
                first,
                {"role": "assistant", "content": blocks},
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": k, "content": r}
                        for k, r in results
                    ],
                },
            ],
        }
    elif kind == "chat/completions":
        req = {
            **req,
            "tool_choice": "auto",
            "messages": [
                first,
                message,
                *[
                    {"role": "tool", "tool_call_id": k, "content": r}
                    for k, r in results
                ],
            ],
        }
    else:
        req = {
            **req,
            "tool_choice": "auto",
            "input": [
                first,
                *reply["output"],
                *[
                    {"type": "function_call_output", "call_id": k, "output": r}
                    for k, r in results
                ],
            ],
        }
    returned = text(kind, post(kind, task + " return", req, stream))
    assert returned.startswith("result: ") and sorted(
        returned[8:].splitlines()
    ) == sorted(r for _, r in results), (kind, task)


def model_order(body):
    # Observe only this synthetic server's tool inputs and authored receipts.
    # The native client may regroup results; association matters more than order.
    blocks = [b for m in body["messages"] for b in mock_model._blocks(m["content"])]
    results = [b for b in blocks if b["type"] == "tool_result"]
    if not results:
        return []
    calls = {b["id"]: b["input"]["id"] for b in blocks if b["type"] == "tool_use"}
    order = []
    for result in results:
        value = calls[result["tool_use_id"]]
        assert value in ("42", "43")
        assert mock_model._tool_text(result["content"]) == "receipt-" + value
        order.append(value)
    assert sorted(order) in (["42"], ["42", "43"])
    assert len(order) == len(calls)
    return order


def exercise(port, key, *, native):
    observed = []
    reply = mock_model._reply

    def record(body):
        observed.append(model_order(body))
        return reply(body)

    with patch.object(mock_model, "_reply", record):
        return run_calls(port, key, native, observed)


def run_calls(port, key, native, observed):
    rows = {}
    for prefix in ("/v1", ""):

        def post(kind, case, payload, stream):
            path = prefix + "/" + kind
            tag = f"{path} {case} {'sse' if stream else 'json'}"
            assert tag not in rows
            req = {**BASE, **payload, "stream": stream}
            observed.clear()
            code, mime, data = call(
                port, key, "POST", path, req, bearer=not prefix, label=label
            )
            assert len(observed) == 1, (tag, len(observed))
            order = observed[0]
            assert bool(order) == case.endswith(" return"), tag
            assert code == 200 and mime == (
                "text/event-stream" if stream else "application/json"
            )
            normalized, extras = normalize(data, req, native)
            rows[tag] = {
                "status": code,
                "mime": mime,
                "sha256": normalized,
                "catalog_fields": extras,
                "events": len(data["frames"]) if stream else 0,
                "paired_results": len(order),
                "received_order": ("reverse" if order == ["43", "42"] else "forward")
                if len(order) > 1
                else None,
            }
            result = decode(kind, data, stream)
            if order:
                assert text(kind, result) == "result: " + "\n".join(
                    "receipt-" + v for v in order
                ), tag
            return result

        for kind in ("messages", "chat/completions", "responses", "completions"):
            prompt = "Synthetic orbit 你好"
            req = {"messages": [{"role": "user", "content": prompt}]}
            if kind == "responses":
                req = {"input": prompt}
            if kind == "completions":
                req = {"prompt": prompt}
            for stream in (False, True):
                label = secrets.token_hex(16)
                assert text(kind, post(kind, "text", req, stream)) == "echo: " + prompt
            if kind.endswith("completions"):
                for flag in (False, True):
                    label = secrets.token_hex(16)
                    with_usage = {**req, "stream_options": {"include_usage": flag}}
                    assert (
                        text(kind, post(kind, f"usage={flag}", with_usage, True))
                        == "echo: " + prompt
                    )
            if kind != "completions":
                for stream in (False, True):
                    for task, reverse in (
                        ("Look up order 42", False),
                        ("lookup batch", False),
                        ("lookup batch", True),
                    ):
                        label = secrets.token_hex(16)
                        tool_sequence(post, kind, task, stream=stream, reverse=reverse)
            print("Checked", prefix + "/" + kind, len(rows), flush=True)
    assert len(rows) == 96
    return rows


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Pass a new report path or --activation-only")
    if sys.argv[1] == "--activation-only":
        config = environment()
        os.umask(0o077)
        with tempfile.TemporaryDirectory() as folder:
            keep = {
                k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ
            }
            os.environ.clear()
            os.environ.update(keep, LANG="C.UTF-8", HOME=folder, TMPDIR=folder)
            os.chdir(folder)
            standard(config, activation_only=True)
        return
    target = Path(sys.argv[1]).resolve()
    if target.exists():
        raise SystemExit("Choose a new report file")
    configs = {
        k: environment(prefix)
        for k, prefix in [("vm2api", "UPSTREAM_"), ("orbit", ""), ("native", "NATIVE_")]
    }
    for i in (0, 1):
        if len({v[i] for v in configs.values()}) != 3:
            raise SystemExit("Use three separate disposable databases of each type")
    if (
        configs["native"][2] != configs["orbit"][2]
        or configs["orbit"][2] == configs["vm2api"][2]
    ):
        raise SystemExit(
            "Use separate upstream and Orbit builds, and the same Orbit build for both Orbit lanes"
        )
    hashes = {}
    for k, (_, _, binary) in configs.items():
        with binary.open("rb") as f:
            hashes[k] = hashlib.file_digest(f, "sha256").hexdigest()
    os.umask(0o077)
    runs = {}
    activations = {}
    with tempfile.TemporaryDirectory() as folder:
        keep = {
            k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ
        }
        os.environ.clear()
        os.environ.update(keep, LANG="C.UTF-8", HOME=folder, TMPDIR=folder)
        os.chdir(folder)
        for k, config in configs.items():
            print("Lane", k, flush=True)
            if k == "native":
                runs[k] = native(config)
            else:
                runs[k], activations[k] = standard(config, reference=k == "vm2api")
    names = list(runs["vm2api"])
    assert all(list(values) == names for values in runs.values())
    rows = []
    differences = []
    reordered = []
    for case in names:
        row = {k: v[case] for k, v in runs.items()}
        if len({(v["status"], v["mime"], v["sha256"]) for v in row.values()}) != 1:
            differences.append(case)
            # Diagnose, but never conceal, a response whose only difference is
            # native CLI grouping. Compare with a separately run forward case.
            forward = case.replace(" reversed return ", " batch return ")
            if (
                forward != case
                and row["vm2api"] == row["orbit"]
                and row["vm2api"]["received_order"] == "reverse"
                and row["native"]["received_order"] == "forward"
                and row["native"] == runs["native"][forward]
                and row["native"]["sha256"] == runs["vm2api"][forward]["sha256"]
            ):
                reordered.append(case)
        rows.append({"case": case, **row})
    result = {
        "upstream": COMMIT,
        "synthetic": True,
        "binary_sha256": hashes,
        "comparisons": len(rows),
        "activation": activations,
        "differences": differences,
        "matches_separate_forward_run": reordered,
        "verified_tool_results": {
            k: sum(r["paired_results"] for r in v.values()) for k, v in runs.items()
        },
        "normalization": [
            "timestamp",
            "consistent generated ID references",
            "independently asserted native Responses catalog",
        ],
        "rows": rows,
    }
    with target.open("x", encoding="utf-8") as out:
        json.dump(result, out, ensure_ascii=False, indent=2)
        out.write("\n")
    print(
        f"Wire comparison: {len(rows)} cases on three lanes, {len(differences)} differences",
        flush=True,
    )
    if differences:
        raise SystemExit("First differences: " + ", ".join(differences[:4]))


if __name__ == "__main__":
    main()
