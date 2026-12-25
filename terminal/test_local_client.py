"""Offline checks of Mac client routing and single-use demo tool."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import bench_client
import client_key
import demo_client
import local_client
import verify_api


class LocalClientTests(unittest.TestCase):
    def test_wrong_key_is_rejected_before_connecting_or_echoing_input(self):
        for call in (
            local_client.runtime,
            verify_api.verify,
            demo_client.demo,
            bench_client.measure,
        ):
            with patch("socket.create_connection") as network:
                for invalid in (
                    "wrong-dummy-key",
                    "sk-vm-" + "1" * 63,
                    "sk-vm-" + "z" * 64,
                ):
                    with self.assertRaises(RuntimeError) as failure:
                        call(8787, invalid)
                    self.assertNotIn(invalid, str(failure.exception))
                network.assert_not_called()
        with (
            patch.object(
                client_key.getpass,
                "getpass",
                side_effect=client_key.getpass.GetPassWarning,
            ),
            self.assertRaises(RuntimeError),
        ):
            client_key.read_key()

    def test_relative_path_cannot_select_executable_inside_another_project(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "claude"
            binary.write_text("#!/bin/sh\nexit 1\n")
            binary.chmod(0o700)
            relative = os.path.relpath(directory)
            with patch.dict(os.environ, PATH=f".::{relative}"):
                self.assertIsNone(local_client.find_cli())
            with patch.dict(os.environ, PATH=f"{relative}:{directory}"):
                self.assertEqual(local_client.find_cli(), str(binary))

    def test_demo_and_text_only_slots_cannot_launch_real_project_tools(self):
        for mode in ("demo", "deepseek", "unknown"):
            with (
                patch.object(local_client, "runtime", return_value={"mode": mode}),
                patch.object(os, "chdir") as chdir,
                patch.object(os, "execve") as launch,
                self.assertRaises(RuntimeError),
            ):
                local_client.launch_project("/abs/claude", "/project", 8787, "test")
            chdir.assert_not_called()
            launch.assert_not_called()

    def test_resume_passes_only_local_client_id_and_keeps_key_out_of_args(self):
        sid = uuid.uuid4()
        with (
            patch.object(local_client, "runtime", return_value={"mode": "native"}),
            patch.object(os, "chdir") as chdir,
            patch.object(os, "execve") as launch,
            patch("builtins.print"),
        ):
            local_client.launch_project("/abs/claude", "/project", 8787, "test", sid)
        chdir.assert_called_once_with("/project")
        path, args, env = launch.call_args.args
        self.assertEqual(path, "/abs/claude")
        self.assertEqual(args, [path, "--model", "sonnet", "--resume", str(sid)])
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "test")

    def test_uses_only_child_environment_for_endpoint_and_slot_key(self):
        before = {
            "ANTHROPIC_API_KEY": "other",
            "ANTHROPIC_BASE_URL": "https://outside.invalid",
            "CLAUDE_CODE_OAUTH_TOKEN": "unrelated",
            "CLAUDE_CODE_EXTRA_BODY": "{}",
            "CLAUDE_CODE_USE_BEDROCK": "1",
            "ANTHROPIC_CUSTOM_HEADERS": "X-Foo: unwanted",
            "PATH": "/usr/bin",
            "HOME": "/sample",
            "CLAUDE_CONFIG_DIR": "/project/profile",
        }
        after = local_client.client_env(8787, "test", before)
        self.assertEqual(after["ANTHROPIC_BASE_URL"], "http://127.0.0.1:8787")
        self.assertEqual(after["ANTHROPIC_AUTH_TOKEN"], "test")
        self.assertEqual(after["ENABLE_TOOL_SEARCH"], "false")
        self.assertEqual(after["CLAUDE_CONFIG_DIR"], "/project/profile")
        self.assertEqual(before["ANTHROPIC_API_KEY"], "other")
        self.assertEqual(before["ANTHROPIC_BASE_URL"], "https://outside.invalid")
        self.assertEqual(
            set(after) & set(before),
            {"HOME", "PATH", "CLAUDE_CONFIG_DIR", "ANTHROPIC_BASE_URL"},
        )

    def test_local_mcp_check_never_starts_a_paid_client(self):
        for mode in ("native", "deepseek"):
            with (
                patch.object(local_client, "runtime", return_value={"mode": mode}),
                patch.object(local_client.subprocess, "run") as launch,
                self.assertRaises(RuntimeError),
            ):
                local_client.probe("claude", 8787, "key")
            launch.assert_not_called()

    def test_examples_never_post_to_real_slots(self):
        for mode in ("native", "deepseek"):
            with patch.object(verify_api, "HTTPConnection") as connect:
                mock = connect.return_value
                response = mock.getresponse.return_value.__enter__.return_value
                response.status = 200
                response.read.return_value = json.dumps(
                    {"mode": mode, "state": "ready"}
                ).encode()
                with self.assertRaises(RuntimeError):
                    verify_api.verify(8787, "sk-vm-" + "0" * 64)
                self.assertEqual(mock.request.call_count, 1)
                self.assertEqual(
                    mock.request.call_args.args[:2], ("GET", "/v1/runtime")
                )

    def test_fixture_tool_rejects_other_arguments_and_second_call(self):
        with tempfile.TemporaryDirectory(prefix="vm2api-local-test-") as directory:
            folder = Path(directory)
            value = "local-fixture-" + "a" * 32
            (folder / "fixture").write_text(value, encoding="ascii")
            script = Path(local_client.__file__).with_name("probe_mcp.py")

            def submit(name, arguments):
                data = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }
                return subprocess.run(
                    [sys.executable, "-I", "-B", str(script), str(folder)],
                    input=json.dumps(data) + "\n",
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=5,
                )

            self.assertIn(
                "error", json.loads(submit("read", {"path": "fixture"}).stdout)
            )
            self.assertIn(
                "error",
                json.loads(submit("lookup", {"id": "42", "path": "fixture"}).stdout),
            )
            self.assertFalse((folder / "called").exists())
            ok = submit("lookup", {"id": "42"})
            self.assertEqual(
                json.loads(ok.stdout)["result"]["content"][0]["text"], value
            )
            self.assertEqual(submit("lookup", {"id": "42"}).returncode, 3)
            self.assertTrue((folder / "repeated").exists())
