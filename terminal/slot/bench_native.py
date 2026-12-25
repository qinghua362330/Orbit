"""原版 Claude Code 直连回环模拟上游的离线对照。运行 python3 -B bench_native.py。

首轮和独立会话从启动进程前计时，续聊从写入消息前计时。首文本指第一个
非空 text_delta，完成指 CLI 输出 result。历史校验和进程清理不计入耗时。
"""

import json
import os
import platform
import selectors
import shutil
import statistics
import subprocess
import tempfile
import uuid
from pathlib import Path
from time import perf_counter_ns

from mock_model import start_mock


def summary(samples):
    return {
        "n": len(samples),
        "median": {
            field: round(statistics.median(s[field] for s in samples), 3)
            for field in samples[0]
        },
        "samples": samples,
    }


def read_events(pipe):
    pending = bytearray()
    with selectors.DefaultSelector() as sel:
        sel.register(pipe, selectors.EVENT_READ)
        while True:
            if not sel.select(60):
                raise TimeoutError("Timed out waiting for Claude Code")
            buf = os.read(pipe.fileno(), 65536)
            if not buf:
                raise RuntimeError("Claude Code stopped before returning a result")
            pending.extend(buf)
            while (pos := pending.find(b"\n")) >= 0:
                line = pending[:pos]
                del pending[: pos + 1]
                if line.strip():
                    arrived = perf_counter_ns()
                    yield arrived, json.loads(line)


def turn(proc, events, session, prompt, start=None, expected=None):
    payload = {"type": "user", "message": {"role": "user", "content": prompt}}
    data = (json.dumps(payload) + "\n").encode()
    if start is None:
        start = perf_counter_ns()
    proc.stdin.write(data)
    proc.stdin.flush()
    first = None
    chunks = []
    for arrived, obj in events:
        if obj.get("parent_tool_use_id"):
            continue
        if obj["type"] == "stream_event":
            event = obj["event"]
            delta = event.get("delta", {})
            if event["type"] == "content_block_delta" and delta["type"] == "text_delta":
                if delta["text"] and first is None:
                    first = arrived
                chunks.append(delta["text"])
        elif obj["type"] == "result":
            if obj.get("is_error") or obj.get("session_id") != session or first is None:
                raise RuntimeError("Missing text, failed turn or unexpected session ID")
            answer = expected if expected is not None else "echo: " + prompt
            if "".join(chunks) != answer or obj.get("result") != answer:
                raise RuntimeError(f"Unexpected CLI response for {prompt!r}")
            return {
                "first_text_ms": round((first - start) / 1e6, 3),
                "complete_ms": round((arrived - start) / 1e6, 3),
            }
    raise RuntimeError("Missing result")


def session_measurements(cli, port, prompts):
    session = str(uuid.uuid4())
    with tempfile.TemporaryDirectory(prefix="native-bench-") as home:
        env = {
            "PATH": os.environ["PATH"],
            "HOME": home,
            "TMPDIR": home,
            "CLAUDE_CONFIG_DIR": str(Path(home) / "config"),
            "XDG_CACHE_HOME": str(Path(home) / "cache"),
            "TERM": "xterm-256color",
            "LANG": "en_US.UTF-8",
            "ANTHROPIC_API_KEY": "offline-fixture",
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "ENABLE_TOOL_SEARCH": "false",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "512",
        }
        cmd = [
            cli,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--model",
            "sonnet",
            "--restricted",
            "--settings",
            '{"disableAllHooks":true,"autoMemoryEnabled":false}',
            "--tools",
            "",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--max-turns",
            "32",
            "--session-id",
            session,
        ]
        launch = perf_counter_ns()
        with subprocess.Popen(
            cmd,
            cwd=home,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as proc:
            events = read_events(proc.stdout)
            try:
                samples = [
                    turn(proc, events, session, prompt, launch if i == 0 else None)
                    for i, prompt in enumerate(prompts)
                ]
                # 每个新进程只可收到本会话的全部历史，检查不参与测量。
                turn(
                    proc,
                    events,
                    session,
                    "history?",
                    expected="\n".join([*prompts, "history?"]),
                )
                return samples
            finally:
                events.close()
                proc.stdin.close()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def benchmark():
    cli = shutil.which("claude")
    if not cli:
        raise RuntimeError("claude not found on PATH")
    mock = start_mock()
    try:
        main = session_measurements(
            cli, mock.server_port, [f"same-{i}" for i in range(13)]
        )
        isolated = [
            session_measurements(cli, mock.server_port, [f"solo-{i}"])[0]
            for i in range(1, 7)
        ]
        return {
            "mode": "native-stream-json-offline-loopback",
            "platform": f"{platform.system()} {platform.machine()}",
            "python": platform.python_version(),
            "history_verified": True,
            "first": main[0],
            "followups": summary(main[1:]),
            "isolated": summary(isolated),
        }
    finally:
        mock.shutdown()
        mock.server_close()


if __name__ == "__main__":
    print(json.dumps(benchmark(), indent=2))
