"""Optional local Codex Responses smoke test using an isolated temporary config."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import gateway
import mock_model

m = mock_model.start_mock()
s = gateway.start_gateway(
    {"local-client": "dummy"}, base_url=f"http://127.0.0.1:{m.server_port}", port=0
)
try:
    with tempfile.TemporaryDirectory() as d:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": d,
            "CODEX_HOME": d,
            "LOCAL_TEST_KEY": "local-client",
            "LANG": "en_US.UTF-8",
        }
        Path(d, "config.toml").write_text(f"""model_provider = "slot"
model = "sonnet"
web_search = "disabled"
check_for_update_on_startup = false
[analytics]
enabled=false
[model_providers.slot]
name = "slot"
base_url = "http://127.0.0.1:{s.server_port}/v1"
env_key = "LOCAL_TEST_KEY"
wire_api = "responses"
request_max_retries=0
stream_max_retries=0
""")
        r = subprocess.run(
            [
                shutil.which("codex"),
                "exec",
                "--skip-git-repo-check",
                "--ephemeral",
                "--sandbox",
                "read-only",
                "Reply hello123",
            ],
            cwd=d,
            env=env,
            capture_output=True,
            check=False,
            text=True,
            timeout=25,
        )
        if r.returncode or "Reply hello123" not in r.stdout:
            raise RuntimeError(r.stderr[-700:])
        print("Codex → Responses → PTY → Claude Code → mock → Codex OK")
finally:
    s.shutdown()
    s.server_close()
    m.shutdown()
    m.server_close()
