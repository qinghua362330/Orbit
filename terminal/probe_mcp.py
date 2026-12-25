"""A read-only MCP test function. No shell, network, or caller-supplied paths."""

import json
import re
import sys
from pathlib import Path


def serve(root):
    if not root.name.startswith("vm2api-local-test-") or not root.is_dir():
        raise SystemExit(2)
    for line in sys.stdin:
        req = json.loads(line)
        if "id" not in req:
            continue
        params = req.get("params", {})
        method = req["method"]
        response = {"jsonrpc": "2.0", "id": req["id"]}
        if method == "initialize":
            response["result"] = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "slotdemo", "version": "1"},
            }
        elif method == "tools/list":
            response["result"] = {
                "tools": [
                    {
                        "name": "lookup",
                        "description": "Read a synthetic order by ID",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"id": {"type": "string"}},
                            "required": ["id"],
                            "additionalProperties": False,
                        },
                        "annotations": {"readOnlyHint": True},
                    }
                ]
            }
        elif (
            method == "tools/call"
            and params.get("name") == "lookup"
            and params.get("arguments") == {"id": "42"}
        ):
            try:
                (root / "called").touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                (root / "repeated").touch(mode=0o600)
                raise SystemExit(3) from None
            marker = (root / "fixture").read_text(encoding="ascii")
            if not re.fullmatch(r"local-fixture-[a-f0-9]{32}", marker):
                raise SystemExit(4)
            response["result"] = {"content": [{"type": "text", "text": marker}]}
        elif method == "ping":
            response["result"] = {}
        else:
            response["error"] = {"code": -32601, "message": "Unsupported test request"}
        print(json.dumps(response), flush=True)


if __name__ == "__main__" and len(sys.argv) == 2:
    serve(Path(sys.argv[1]))
