"""Launch the official local Claude Code client with this slot as its Messages endpoint."""

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from client_key import read_key, valid_key


def find_cli():
    # Resolve before changing projects. Relative PATH entries would otherwise
    # let the destination project substitute a different program after chdir.
    paths = [
        path
        for path in os.environ.get("PATH", os.defpath).split(os.pathsep)
        if os.path.isabs(path)
    ]
    return shutil.which("claude", path=os.pathsep.join(paths)) if paths else None


def runtime(port, key):
    if not (1 <= port <= 65535 and valid_key(key)):
        raise RuntimeError("本机端口或 Key 无效。")
    with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as conn:
        conn.request("GET", "/v1/runtime", headers={"x-api-key": key})
        with conn.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(
                    f"槽位检查返回 HTTP {response.status}。请检查端口和槽位 Key。"
                )
            info = json.loads(response.read(65536))
    if info.get("state") != "ready" or info.get("mode") not in (
        "demo",
        "native",
        "deepseek",
    ):
        raise RuntimeError("请先在面板中启动这个槽位。")
    return info


def client_env(port, key, source):
    # Only change this child process. Never read or write Claude's credentials
    # directory, a global settings file or the user's shell profile.
    env = {
        name: value
        for name, value in source.items()
        if not name.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_", "CLAUDE_CODE_OAUTH_"))
        and name not in ("CLAUDE_CODE_EXTRA_BODY", "CLAUDECODE", "SLOT_API_KEY")
    }
    skip_proxy = ",".join(
        part
        for part in (
            source.get("NO_PROXY") or source.get("no_proxy"),
            "127.0.0.1,localhost",
        )
        if part
    )
    env.update(
        ANTHROPIC_BASE_URL=f"http://127.0.0.1:{port}",
        ANTHROPIC_AUTH_TOKEN=key,
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        CLAUDE_CODE_MAX_RETRIES="0",
        # Send the available catalog up front. A lazy tool_reference
        # reply is not an MCP stdio result and cannot activate a VM tool.
        ENABLE_TOOL_SEARCH="false",
        NO_PROXY=skip_proxy,
        no_proxy=skip_proxy,
    )
    return env


def probe(cli, port, key):
    """Exercise a real local Skill and a single read-only stdio MCP function."""
    if runtime(port, key)["mode"] != "demo":
        raise RuntimeError("自测只允许离线演示槽，没有发送模型消息。")
    with tempfile.TemporaryDirectory(prefix="vm2api-local-test-") as folder:
        root = Path(folder)
        project = root / "project"
        skill = project / ".claude" / "skills" / "slot-check"
        skill.mkdir(parents=True)
        # The trigger is present only in the skill body. The answer exists
        # only in a local fixture, never in a prompt or tool description.
        (skill / "SKILL.md").write_text(
            "---\nname: slot-check\ndescription: Verify a local sample\n---\n"
            "slot-local-probe lookup order 42 using mcp__slotdemo__lookup.\n",
            encoding="utf-8",
        )
        value = "local-fixture-" + secrets.token_hex(16)
        (root / "fixture").write_text(value, encoding="ascii")
        mcp = {
            "mcpServers": {
                "slotdemo": {
                    "type": "stdio",
                    "command": sys.executable,
                    "args": [
                        "-I",
                        "-B",
                        str(Path(__file__).resolve().with_name("probe_mcp.py")),
                        str(root),
                    ],
                }
            }
        }
        env = client_env(
            port,
            key,
            {
                "HOME": str(root),
                "CLAUDE_CONFIG_DIR": str(root / "config"),
                "TMPDIR": str(root),
                "LANG": "en_US.UTF-8",
                "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
                "DISABLE_AUTOUPDATER": "1",
                "ENABLE_TOOL_SEARCH": "false",
            },
        )
        cmd = [
            str(cli),
            "-p",
            "--model",
            "sonnet",
            "--output-format",
            "json",
            "--max-turns",
            "3",
            "--no-session-persistence",
            "--setting-sources",
            "project",
            "--tools",
            "Skill",
            "--permission-mode",
            "dontAsk",
            "--strict-mcp-config",
            "--mcp-config",
            json.dumps(mcp),
            "--allowedTools",
            "mcp__slotdemo__lookup",
        ]
        if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").exists():
            # Do not permit even a misconfigured test CLI to contact a provider.
            policy = (
                "(version 1) (allow default) (deny network-outbound) "
                f'(allow network-outbound (remote tcp "localhost:{port}"))'
            )
            cmd = ["/usr/bin/sandbox-exec", "-p", policy, *cmd]
        run = subprocess.run(
            cmd,
            input="/slot-check",
            cwd=project,
            env=env,
            text=True,
            capture_output=True,
            timeout=120,
            check=False,
        )
        if run.returncode or not (root / "called").exists():
            raise RuntimeError(
                "本机 Skill 或 MCP 未完成调用。请检查客户端版本和演示槽是否运行。"
            )
        if (root / "repeated").exists():
            raise RuntimeError("测试工具出现重复调用，第二次执行已阻止。")
        if json.loads(run.stdout).get("result") != "result: " + value:
            raise RuntimeError("工具结果未从原会话返回，请检查本机演示槽用量。")
    print(
        "✓ 本机 Skill 已加载，MCP 只执行了一次，槽内 Claude Code 返回了匹配的随机值。"
    )


def launch_project(cli, project, port, key, resume=None):
    mode = runtime(port, key)["mode"]
    if mode == "demo":
        raise RuntimeError("演示槽只接受 --check 自测。自己的项目请使用原生槽。")
    if mode != "native":
        raise RuntimeError("本机完整工具接入请使用原生槽。")
    argv = [cli, "--model", "sonnet"]
    if resume:
        argv.extend(["--resume", str(resume)])
    print("已连接本机槽位。项目工具由本机 Claude Code 按本机权限执行。", flush=True)
    os.chdir(project)
    os.execve(cli, argv, client_env(port, key, os.environ))


def main():
    parser = argparse.ArgumentParser(
        description="让 Mac 上的 Claude Code 使用本机终端槽，保留本机项目工具。"
    )
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument(
        "--project",
        type=Path,
        default=Path.cwd(),
        help="打开的本机项目目录，默认是当前目录",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--check", action="store_true", help="仅在离线演示槽验证临时 Skill 和 MCP"
    )
    action.add_argument(
        "--resume",
        type=uuid.UUID,
        metavar="UUID",
        help="从本机 Claude Code 会话 ID 恢复当前项目对话，不使用槽内的会话 ID",
    )
    opts = parser.parse_args()
    cli = find_cli()
    if not cli:
        parser.error("请安装官方 Claude Code，并将它的绝对目录放入 PATH。")
    if (
        not sys.stdin.isatty()
        or not opts.project.is_dir()
        or not 1 <= opts.port <= 65535
    ):
        parser.error("请在终端里运行，并指定有效的本机项目目录和端口。")
    key = read_key()
    if opts.check:
        probe(cli, opts.port, key)
        return
    launch_project(cli, opts.project, opts.port, key, opts.resume)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        sys.exit(str(exc))
    except (
        OSError,
        ValueError,
        HTTPException,
        AttributeError,
        subprocess.TimeoutExpired,
    ):
        sys.exit("本机终端槽连接或验证失败，请检查服务、端口和本机 Claude Code。")
