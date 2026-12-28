"""Private stdio MCP server. Only relay data, never run client-supplied commands."""

import json
import os
import queue
import sys
import threading
import time
import uuid
from pathlib import Path

lock = threading.Lock()


def publish(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


def respond(req, result=None, error=None):
    reply = {"jsonrpc": "2.0", "id": req["id"]}
    if error:
        reply["error"] = {"code": -32601, "message": error}
    else:
        reply["result"] = result
    with lock:
        print(json.dumps(reply), flush=True)


def refresh_catalog(root):
    update = root / "catalog.next"
    if not update.exists():
        return
    with lock:
        if update.exists():
            os.replace(update, root / "catalog.json")
            print(
                json.dumps(
                    {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
                ),
                flush=True,
            )


def relay(root, req, timeout, inbox):
    try:
        token = uuid.uuid4().hex
        p = req["params"]
        publish(
            root / (token + ".call"),
            {
                "name": p["name"],
                "input": p.get("arguments", {}),
                "id": p.get("_meta", {}).get("claudecode/toolUseId"),
            },
        )
        inbox.put((root / (token + ".reply"), req["id"], time.monotonic() + timeout))
    except (KeyError, ValueError, OSError, TypeError, AttributeError):
        respond(req, error="Tool relay ended")


def collect_replies(root, inbox, dynamic):
    # A single consumer for the private result files, regardless of how many
    # tools were requested. Idle bridges sleep until a new callback arrives.
    pending = {}
    check_at = 0.0
    while True:
        wait = max(0.0, check_at - time.monotonic()) if pending else None
        try:
            item = inbox.get(timeout=wait)
        except queue.Empty:
            pass
        else:
            if item is None:
                return
            path, request_id, deadline = item
            pending[path] = (request_id, deadline)
        now = time.monotonic()
        if now < check_at:
            continue
        if dynamic:
            try:
                refresh_catalog(root)
            except OSError:
                for request_id, _ in pending.values():
                    respond({"id": request_id}, error="Tool relay ended")
                pending.clear()
                continue
        flushed = False
        for path, (request_id, deadline) in list(pending.items()):
            try:
                if now < deadline:
                    if not path.exists():
                        continue
                    result = json.loads(path.read_text(encoding="utf-8"))
                    respond({"id": request_id}, result)
                    flushed = True
                else:
                    respond({"id": request_id}, error="Tool relay ended")
            except (OSError, ValueError):
                respond({"id": request_id}, error="Tool relay ended")
            del pending[path]
        check_at = time.monotonic() + (0.001 if flushed else 0.004)


def result_readers(tools):
    # These private MCP operations only read replies. They never invoke a
    # user's tools. Hints belong to this stdio server, never to the caller's
    # catalog, tool_use blocks, permission rules, or hosted tools.
    return [{**tool, "annotations": {"readOnlyHint": True}} for tool in tools]


def serve(root):
    settings = json.loads((root / "tools.json").read_text(encoding="utf-8"))
    dynamic = settings.get("dynamic", False)
    inbox = None
    for line in sys.stdin:
        req = json.loads(line)
        if "id" not in req:
            continue
        method = req.get("method")
        if method == "initialize":
            respond(
                req,
                {
                    "protocolVersion": req["params"]["protocolVersion"],
                    "capabilities": {"tools": {"listChanged": True} if dynamic else {}},
                    "serverInfo": {"name": "slot", "version": "1.0"},
                },
            )
        elif method == "tools/list":
            updated = root / "catalog.json"
            if dynamic and updated.exists():
                catalog = json.loads(updated.read_text(encoding="utf-8"))
                respond(req, {"tools": result_readers(catalog["tools"])})
                publish(root / "tools.ready", catalog["revision"])
            else:
                respond(req, {"tools": result_readers(settings["tools"])})
        elif method == "tools/call":
            if inbox is None:
                inbox = queue.SimpleQueue()
                threading.Thread(
                    target=collect_replies, args=(root, inbox, dynamic), daemon=True
                ).start()
            relay(root, req, settings["timeout"], inbox)
        elif method == "ping":
            respond(req, {})
        else:
            respond(req, error="Unsupported method")
    if inbox is not None:
        inbox.put(None)


if __name__ == "__main__":
    serve(Path(sys.argv[1]))
