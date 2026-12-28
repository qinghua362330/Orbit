"""Run a preinstalled Claude Code only against this test's loopback model."""

import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import SkipTest
from unittest.mock import patch

import mock_model
from runtime import Slot


def launch_options(test, request):
    """Capture the production slot's option mapping before it can open a PTY."""
    slot = Slot("offline")
    test.addCleanup(slot.close)
    with (
        patch("runtime.shutil.which", return_value="/fixture/claude"),
        patch("runtime.apply_proxy", side_effect=lambda env: env),
        patch("runtime.Terminal", side_effect=InterruptedError) as launch,
        test.assertRaises(InterruptedError),
    ):
        slot.launch(request, "http://127.0.0.1:1", 5)
    command, _, environment = launch.call_args.args
    # Never copy paths, proxy settings, keys, tool settings or session IDs.
    model = command[command.index("--model") + 1]
    effort = command[command.index("--effort") + 1] if "--effort" in command else None
    settings = {
        name: environment[name]
        for name in ("CLAUDE_CODE_MAX_OUTPUT_TOKENS", "CLAUDE_CODE_EXTRA_BODY")
        if name in environment
    }
    return model, effort, settings


class SandboxedCli:
    """Opt in with ORBIT_TEST_FILE_CLI on macOS. Nothing is downloaded."""

    def __init__(self, test):
        if sys.platform != "darwin" or not os.environ.get("ORBIT_TEST_FILE_CLI"):
            raise SkipTest("Set ORBIT_TEST_FILE_CLI to a local Claude binary on macOS")
        cli = Path(os.environ["ORBIT_TEST_FILE_CLI"]).resolve(strict=True)
        mock = mock_model.start_mock()
        test.addCleanup(mock.server_close)
        test.addCleanup(mock.shutdown)
        self.test = test
        self.observed = []
        reply = mock_model._reply

        def record(body):
            self.observed.append(body)
            return reply(body)

        test.enterContext(patch.object(mock_model, "_reply", record))
        # No inherited credentials, project files, CLI writes or remote network.
        home = "/private/var/empty"
        sb = f"""
            (version 1)
            (allow default)
            (deny file-write*)
            (allow file-write* (literal "/dev/null"))
            (deny file-read* (subpath (param "USER_HOME")))
            (allow file-read* (literal (param "CLI")))
            (allow file-read-metadata (subpath (param "USER_HOME")))
            (deny network-outbound)
            (allow network-outbound (remote tcp "localhost:{mock.server_port}"))
            (deny mach-lookup (global-name "com.apple.securityd"))
        """
        self.env = {
            "HOME": home,
            "TMPDIR": home,
            "CLAUDE_CONFIG_DIR": home,
            "PATH": "/usr/bin:/bin",
            "LANG": "en_US.UTF-8",
            "BROWSER": "/usr/bin/false",
            "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_DISABLE_FEATURE_FLAGS": "1",
            "CLAUDE_CODE_MAX_RETRIES": "0",
            "ANTHROPIC_API_KEY": "offline-fixture",
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{mock.server_port}",
            "NO_PROXY": "127.0.0.1,localhost",
        }
        self.cmd = [
            "/usr/bin/sandbox-exec",
            "-D",
            f"USER_HOME={Path.home()}",
            "-D",
            f"CLI={cli}",
            "-p",
            sb,
            str(cli),
            "--restricted",
            "--settings",
            '{"disableAllHooks":true,"autoMemoryEnabled":false}',
            "-p",
            "--model",
            "sonnet",
            "--tools",
            "",
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--verbose",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--max-turns",
            "1",
            "--no-session-persistence",
        ]

    def send(self, event, *, options=None):
        self.observed.clear()
        env = self.env.copy()
        cmd = self.cmd.copy()
        if options is not None:
            model, effort, settings = launch_options(self.test, options)
            cmd[cmd.index("--model") + 1] = model
            if effort:
                cmd.extend(["--effort", effort])
            env.update(settings)
        result = subprocess.run(
            cmd,
            cwd=env["HOME"],
            env=env,
            input=json.dumps(event) + "\n",
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.test.assertEqual(result.returncode, 0)
        self.test.assertTrue(
            any(
                reply.get("type") == "result" and reply.get("is_error") is False
                for reply in map(json.loads, result.stdout.splitlines())
            )
        )
        self.test.assertEqual(len(self.observed), 1)
        return self.observed[0]
