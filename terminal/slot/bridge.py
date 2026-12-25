"""Private stdio MCP server. Only relay data, never run client-supplied commands."""

import json
import os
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


def relay(root, req, timeout):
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
        end = time.monotonic() + timeout
        answer = root / (token + ".reply")
        while time.monotonic() < end:
            if answer.exists():
                respond(req, json.loads(answer.read_text(encoding="utf-8")))
                return
            time.sleep(0.004)
    except (KeyError, ValueError, OSError):
        pass
    respond(req, error="Tool relay ended")


def serve(root):
    settings = json.loads((root / "tools.json").read_text(encoding="utf-8"))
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
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "slot", "version": "1.0"},
                },
            )
        elif method == "tools/list":
            respond(req, {"tools": settings["tools"]})
        elif method == "tools/call":
            threading.Thread(
                target=relay, args=(root, req, settings["timeout"]), daemon=True
            ).start()
        elif method == "ping":
            respond(req, {})
        else:
            respond(req, error="Unsupported method")


if __name__ == "__main__":
    serve(Path(sys.argv[1]))
