"""Run Claude Code as BOTH the API client and the slot. No external API calls."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

if __name__ == "__main__" and sys.argv[1:] == ["mcp"]:
    for line in sys.stdin:
        q = json.loads(line)
        if "id" not in q:
            continue
        m = q["method"]
        p = q.get("params", {})
        if m == "initialize":
            out = {
                "protocolVersion": p["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "client", "version": "1"},
            }
        elif m == "tools/list":
            out = {
                "tools": [
                    {
                        "name": "lookup",
                        "description": "Look up test order",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"id": {"type": "string"}},
                            "required": ["id"],
                        },
                    }
                ]
            }
        elif m == "tools/call":
            if p["name"] != "lookup" or p["arguments"] != {"id": "42"}:
                raise ValueError
            # Only the outer client has this file.
            out = {
                "content": [
                    {
                        "type": "text",
                        "text": Path(os.environ["HOME"], "fixture").read_text(),
                    }
                ]
            }
        else:
            out = {}
        print(json.dumps({"jsonrpc": "2.0", "id": q["id"], "result": out}), flush=True)
    sys.exit(0)


class ClientTest(unittest.TestCase):
    def test_cli_with_default_tool_catalog_and_resume(self):
        import mock_model
        from gateway import start_gateway

        mock = mock_model.start_mock()
        self.addCleanup(mock.server_close)
        self.addCleanup(mock.shutdown)
        key = "offline-fixture-default"
        gateway = start_gateway(
            [key], port=0, base_url=f"http://127.0.0.1:{mock.server_port}"
        )
        self.addCleanup(gateway.server_close)
        self.addCleanup(gateway.shutdown)
        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(mock_model, "_reply", wraps=mock_model._reply) as wire,
        ):
            env = {
                "PATH": os.environ["PATH"],
                "HOME": d,
                "TMPDIR": d,
                "CLAUDE_CONFIG_DIR": d + "/cfg",
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{gateway.server_port}",
                "ANTHROPIC_API_KEY": key,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "CLAUDE_CODE_MAX_RETRIES": "0",
                "DISABLE_AUTOUPDATER": "1",
            }
            session = str(uuid.uuid4())
            # No --bare, --tools or custom MCP catalog on the outside. Only the
            # outer CLI can execute these tools, here the mock requests none.
            for flag, prompt in (
                ("--session-id", "client-first-42"),
                ("--resume", "history? client-last-84"),
            ):
                proc = subprocess.run(
                    [
                        shutil.which("claude"),
                        "-p",
                        "--model",
                        "sonnet",
                        "--output-format",
                        "json",
                        "--max-turns",
                        "2",
                        flag,
                        session,
                    ],
                    cwd=d,
                    env=env,
                    input=prompt,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=55,
                )
                self.assertEqual(
                    proc.returncode, 0, proc.stdout[-500:] + proc.stderr[-200:]
                )
                answer = json.loads(proc.stdout)["result"]
                self.assertIn(prompt, answer)
                self.assertEqual(answer.count("client-first-42"), 1)
            self.assertEqual(wire.call_count, 2)
            received = wire.call_args.args[0]
            names = {tool["name"] for tool in received["tools"]}
            self.assertIn("mcp__slot__Bash", names)
            self.assertIn("mcp__slot__Read", names)
            self.assertNotIn("Bash", names)
            self.assertNotIn("Read", names)
            self.assertEqual(len(gateway.saved), 1)

    def test_cli_to_cli(self):
        from gateway import start_gateway
        from mock_model import start_mock

        mock = start_mock()
        self.addCleanup(mock.server_close)
        self.addCleanup(mock.shutdown)
        gateway = start_gateway(
            {"local-client": "demo"},
            port=0,
            base_url=f"http://127.0.0.1:{mock.server_port}",
        )
        self.addCleanup(gateway.server_close)
        self.addCleanup(gateway.shutdown)
        self.exercise(gateway, "local-client")

    def exercise(self, gateway, key):
        with tempfile.TemporaryDirectory() as d:
            value = "Only on client " + os.urandom(6).hex()
            Path(d, "fixture").write_text(value)
            env = {
                "PATH": os.environ["PATH"],
                "HOME": d,
                "CLAUDE_CONFIG_DIR": d + "/cfg",
                "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{gateway.server_port}",
                "ANTHROPIC_API_KEY": key,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "ENABLE_TOOL_SEARCH": "false",
            }
            mcp = {
                "mcpServers": {
                    "client": {
                        "command": sys.executable,
                        "args": ["-B", str(Path(__file__).resolve()), "mcp"],
                    }
                }
            }
            cmd = [
                shutil.which("claude"),
                "--bare",
                "-p",
                "--model",
                "sonnet",
                "--tools",
                "",
                "--strict-mcp-config",
                "--mcp-config",
                json.dumps(mcp),
                "--allowedTools",
                "mcp__client__lookup",
                "--output-format",
                "json",
                "--max-turns",
                "3",
            ]
            r = subprocess.run(
                cmd,
                cwd=d,
                env=env,
                input="lookup order 42",
                capture_output=True,
                check=False,
                text=True,
                timeout=30,
            )
            self.assertEqual(r.returncode, 0, r.stdout[-600:] + r.stderr[-200:])
            self.assertEqual(json.loads(r.stdout)["result"], "result: " + value)


if __name__ == "__main__":
    unittest.main()
