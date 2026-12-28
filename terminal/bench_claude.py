"""Time a synthetic multi-turn conversation with an unmodified local Claude Code.

The CLI only knows a one-run loopback token. Orbit receives the original
Messages bytes over verified HTTPS, optionally gzip encoded. Only one POST is
permitted per requested turn. No request, reply, account or session is printed.
All client timestamps start at launch on turn one, then at each stdin write.
"""

import argparse
import contextlib
import http.server
import json
import os
import random
import re
import secrets
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter_ns

from client_key import read_key
from local_client import find_cli
from orbit_transport import OrbitTransport

MODEL = "claude-opus-5-6"
MAX_BODY = 512 * 1024
MAX_FRAME = 128 * 1024
MAX_REPLY = 1024 * 1024


def _ms(start, end=None):
    return round(((end if end is not None else perf_counter_ns()) - start) / 1e6, 3)


def _require(value):
    if not value:
        raise RuntimeError("本轮未通过校验，已停止。")


def conversation(long=False):
    tag = "QC" + secrets.token_hex(3).upper()
    first = f"Remember the tag {tag} for this chat. Reply only OK. No tools."
    if long:
        words = (
            "red green blue white black gold gray brown yellow orange pink purple "
            "silver lake tree rock sun moon sky star light wind day night cat dog "
            "bird house game book cup door"
        ).split()
        corpus = " ".join(random.Random(581472).choices(words, k=25500))
        first = f"Tag {tag}. Ignore the following inert word list for a latency exercise. {corpus} {first}"
    return [
        (first, "OK"),
        ("Reply with only my original tag. No tools.", tag),
        ("Again, what was the tag? Just the tag. No tools.", tag),
        ("One last time, only the original tag. No tools.", tag),
    ]


def _mark(stats, prefix, event, when):
    kind = event.get("type")
    if kind == "message_start":
        stats.setdefault(prefix + "_event_ms", when)
    elif kind in ("content_block_start", "content_block_delta"):
        block = event.get("delta") or event.get("content_block", {})
        typ = block.get("type", "")
        _require("tool" not in typ)
        if typ in ("thinking", "thinking_delta", "redacted_thinking"):
            stats.setdefault(prefix + "_thinking_ms", when)
        if typ in ("text", "text_delta") and block.get("text", "").strip():
            stats.setdefault(prefix + "_text_ms", when)
    elif kind == "message_stop":
        stats[prefix + "_stop_ms"] = when
    elif kind == "error":
        raise RuntimeError("模型未完成回复。")


class Frames:
    """Observe SSE data without delaying or re-encoding any forwarded bytes."""

    def __init__(self, stats):
        self.stats = stats
        self.pending = bytearray()
        self.total = 0

    def feed(self, chunk, when):
        self.total += len(chunk)
        _require(self.total <= MAX_REPLY)
        self.pending.extend(chunk)
        while match := re.search(rb"\r?\n\r?\n", self.pending):
            _require(match.start() <= MAX_FRAME)
            lines = self.pending[: match.start()].splitlines()
            del self.pending[: match.end()]
            data = b"\n".join(
                line[5:].lstrip(b" ") for line in lines if line.startswith(b"data:")
            )
            if data:
                _mark(self.stats, "wire", json.loads(data), when)
        _require(len(self.pending) <= MAX_FRAME)


def _events(pipe):
    pending = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(pipe, selectors.EVENT_READ)
        while selector.select(112):
            piece = os.read(pipe.fileno(), 65536)
            _require(piece)
            pending.extend(piece)
            _require(len(pending) <= MAX_REPLY)
            while (pos := pending.find(b"\n")) >= 0:
                line = pending[:pos]
                del pending[: pos + 1]
                if line.strip():
                    yield perf_counter_ns(), json.loads(line)
    raise TimeoutError("本地 CLI 超时。")


class Turn:
    def __init__(self, index):
        self.stats = {"turn": index + 1}
        self.started = None
        self.sent = False
        self.done = threading.Event()
        self.receipt = None


class Probe(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, transport, model, prompts, optimize):
        self.transport = transport
        self.model = model
        self.prompts = prompts
        self.optimize = optimize
        self.session = str(uuid.uuid4())
        self.local_token = "probe-" + secrets.token_hex(32)
        self.guard = threading.Lock()
        self.active = self.connect = self.remote_session = None
        self._effort_marker = None
        super().__init__(("127.0.0.1", 0), Handler)

    def handle_error(self, request, client_address):
        # Socket errors must never echo inbound or response bytes.
        pass

    def reserve(self, raw, session):
        doc = json.loads(raw)
        _require(session == self.session and doc["model"] == self.model)
        _require(doc["stream"] is True and 0 < doc["max_tokens"] <= 512)
        _require(not any(doc.get(k) for k in ("tools", "mcp_servers", "container")))
        _require(self.local_token.encode() not in raw)
        system = doc.get("system", "")
        _require(
            isinstance(system, str)
            or isinstance(system, list)
            and all(
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
                for block in system
            )
        )
        with self.guard:
            turn = self.active
            _require(turn is not None and not turn.sent)
            k = turn.stats["turn"]
            msgs = doc["messages"]
            _require(isinstance(msgs, list))
            # Claude Code 2.1.357 inserts the --effort marker after the first
            # user. Its cacheable text block becomes a string on later turns.
            # Validate this single marker without rewriting raw request bytes.
            marker = None
            if len(msgs) > 1 and msgs[1].get("role") == "system":
                item = msgs[1]
                _require(set(item) == {"role", "content", "output_config"})
                _require(item["output_config"] == {"effort": "medium"})
                marker = item["content"]
                if isinstance(marker, list):
                    _require(len(marker) == 1 and marker[0].get("type") == "text")
                    marker = marker[0].get("text")
                _require(isinstance(marker, str) and len(marker) <= 16384)
                msgs = [msgs[0], *msgs[2:]]
            _require(k == 1 or marker == self._effort_marker)
            _require(len(msgs) == 2 * k - 1)
            for index, m in enumerate(msgs):
                assistant = index % 2 == 1
                _require(m["role"] == ("assistant" if assistant else "user"))
                prompt, expected = self.prompts[index // 2]
                content = m["content"]
                if isinstance(content, list):
                    # Compare visible text only. Preserve the CLI's original
                    # reasoning blocks, signatures and cache annotations on wire.
                    _require(assistant or len(content) == 1)
                    text = []
                    for block in content:
                        kind = block["type"]
                        if assistant and kind in (
                            "reasoning",
                            "thinking",
                            "redacted_thinking",
                        ):
                            continue
                        _require(kind == "text" and isinstance(block.get("text"), str))
                        text.append(block["text"])
                    content = "".join(text)
                _require(isinstance(content, str))
                _require(
                    content.strip() == expected if assistant else content == prompt
                )
            self._effort_marker = marker
            turn.sent = True
            return turn


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def setup(self):
        super().setup()
        self.connection.settimeout(115)

    def log_message(self, *args):
        pass

    def reject(self, status=400):
        self.close_connection = True
        self.send_response(status)
        self.send_header("X-Should-Retry", "false")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_POST(self):
        start = perf_counter_ns()
        turn = None
        replied = False
        try:
            probe = self.server
            _require(self.client_address[0] == "127.0.0.1")
            _require(self.headers.get_all("Host") == [f"127.0.0.1:{probe.server_port}"])
            _require(self.headers.get_all("x-api-key") == [probe.local_token])
            _require(
                self.headers.get_all("x-claude-code-session-id") == [probe.session]
            )
            _require(self.path in ("/v1/messages", "/v1/messages?beta=true"))
            _require("transfer-encoding" not in self.headers)
            _require(len(self.headers.get_all("Content-Length", [])) == 1)
            size = int(self.headers["Content-Length"])
            _require(0 < size <= MAX_BODY)
            raw = self.rfile.read(size)
            _require(len(raw) == size)
            turn = probe.reserve(raw, self.headers.get("x-claude-code-session-id"))
            stats = turn.stats
            stats["request_ready_ms"] = _ms(turn.started, start)
            stats["loopback_ms"] = _ms(start)
            frames = Frames(stats)

            def headers(status, fields):
                nonlocal replied
                stats["status"] = status
                if status != 200:
                    replied = True
                    self.reject(status if 400 <= status <= 599 else 502)
                    return
                _require(
                    fields.get("content-type", "")
                    .lower()
                    .startswith("text/event-stream")
                )
                turn.receipt = fields.get("x-request-id")
                sid = fields.get("x-session-id")
                _require(turn.receipt and sid)
                if probe.remote_session is None:
                    probe.remote_session = sid
                stats["same_session"] = sid == probe.remote_session
                stats["history"] = fields.get("x-orbit-history")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                replied = True

            def chunk(data):
                arrived = _ms(turn.started)
                self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                self.wfile.flush()
                frames.feed(data, arrived)

            if probe.connect is not None:
                waiting = perf_counter_ns()
                stats["preconnect"] = probe.connect.result(timeout=100)
                stats["preconnect_wait_ms"] = _ms(waiting)
                probe.connect = None
            stats["transport_start_ms"] = _ms(turn.started)
            net = probe.transport.stream(
                raw,
                dict(self.headers),
                headers,
                chunk,
                compress=probe.optimize,
                query=self.path.partition("?")[2],
            )
            stats["transport"] = net
            if net["status"] == 200:
                _require("wire_stop_ms" in stats)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except Exception:
            self.close_connection = True
            if not replied:
                with contextlib.suppress(OSError):
                    self.reject()
        finally:
            if turn is not None:
                turn.done.set()


def client_command(cli, root, probe):
    env = {
        "PATH": os.defpath,
        "HOME": str(root),
        "TMPDIR": str(root),
        "CLAUDE_CONFIG_DIR": str(root / "config"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{probe.server_port}",
        "ANTHROPIC_API_KEY": probe.local_token,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_MAX_RETRIES": "0",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "512",
        "DISABLE_AUTOUPDATER": "1",
        "ENABLE_TOOL_SEARCH": "false",
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
    }
    args = [
        cli,
        "--restricted",
        "--settings",
        '{"disableAllHooks":true,"autoMemoryEnabled":false}',
        "-p",
        "--model",
        probe.model,
        "--tools",
        "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--verbose",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--include-partial-messages",
        "--max-turns",
        "4",
        "--no-session-persistence",
        "--effort",
        "medium",
        "--session-id",
        probe.session,
    ]
    return args, env


def _turn(proc, events, probe, index, start):
    prompt, expected = probe.prompts[index]
    data = (
        json.dumps(
            {"type": "user", "message": {"role": "user", "content": prompt}}
        ).encode()
        + b"\n"
    )
    turn = Turn(index)
    with probe.guard:
        turn.started = start if start is not None else perf_counter_ns()
        probe.active = turn
    proc.stdin.write(data)
    proc.stdin.flush()
    row = turn.stats
    for at, event in events:
        when = _ms(turn.started, at)
        if event.get("parent_tool_use_id"):
            continue
        if event.get("type") == "system" and event.get("subtype") == "init":
            row["cli_init_ms"] = when
        elif event["type"] == "stream_event":
            _require(event.get("session_id", probe.session) == probe.session)
            _mark(row, "client", event["event"], when)
        elif event["type"] == "result":
            _require(turn.done.wait(4))
            _require(
                not event.get("is_error")
                and event.get("session_id") == probe.session
                and event.get("result", "").strip() == expected
            )
            _require(
                "wire_text_ms" in row
                and "client_text_ms" in row
                and "wire_stop_ms" in row
                and row.get("transport", {}).get("status") == 200
                and row["same_session"]
            )
            row["result_ms"] = when
            summarize(row)
            return turn
    raise RuntimeError("没有收到结果。")


def summarize(row):
    # Subtract the gateway's cumulative header clock once. It already includes
    # queueing, checks and the worker. Never add body time to the upload again.
    net = row["transport"]
    header = net["client_headers_ms"]
    gateway = net["server"].get("orbit-ingress")
    request = net["edge"].get("request_ms")
    upstream = net["edge"].get("upstream_ms")
    # Different clocks and rounding can reverse the observed bounds. Preserve
    # the raw samples but do not present a negative residual as measured time.
    for field, outer, inner in (
        ("cli_delivery_ms", row.get("client_text_ms"), row.get("wire_text_ms")),
        ("outside_gateway_to_headers_ms", header, gateway),
        ("edge_before_upstream_ms", request, upstream),
        ("outside_edge_ms", header, request),
    ):
        if outer is not None and inner is not None and 0 <= inner <= outer:
            row[field] = round(outer - inner, 3)


def measure(transport, cli, *, turns=3, model=MODEL, long=False, optimize=True):
    _require(type(turns) is int and 1 <= turns <= 4 and (not long or turns <= 2))
    _require(
        re.fullmatch(r"claude-(?:sonnet|opus|haiku)-[0-9]+-[0-9]+(?:-[0-9]{8})?", model)
    )
    prompts = conversation(long)[:turns]
    with (
        tempfile.TemporaryDirectory(prefix="orbit-ttft-") as directory,
        contextlib.closing(transport),
        Probe(transport, model, prompts, optimize) as probe,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        root = Path(directory).resolve()
        args, env = client_command(cli, root, probe)
        thread = threading.Thread(
            target=probe.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            launch = perf_counter_ns()
            if optimize:
                probe.connect = executor.submit(transport.preconnect)
            with subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                cwd=root,
                start_new_session=True,
            ) as proc:
                try:
                    events = _events(proc.stdout)
                    return [
                        _turn(proc, events, probe, i, launch if i == 0 else None)
                        for i in range(turns)
                    ]
                finally:
                    with contextlib.suppress(OSError):
                        proc.stdin.close()
                    try:
                        proc.wait(5)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGTERM)
                        try:
                            proc.wait(3)
                        except subprocess.TimeoutExpired:
                            with contextlib.suppress(ProcessLookupError):
                                os.killpg(proc.pid, signal.SIGKILL)
        finally:
            probe.shutdown()
            thread.join(2)


def main():
    parser = argparse.ArgumentParser(
        description="用本机官方 Claude Code 测 Orbit 首字，每轮发送一次合成问题，会消耗模型额度。"
    )
    parser.add_argument("--base-url", required=True, help="HTTPS 根路径，末尾不含 /v1")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--turns", default=3, type=int, choices=(1, 2, 3, 4))
    parser.add_argument("--long", action="store_true", help="长上下文，仅允许一至两轮")
    parser.add_argument("--plain", action="store_true", help="不预连接，不压缩请求体")
    args = parser.parse_args()
    if args.long and args.turns > 2:
        parser.error("长测最多两轮，请指定 --turns 1 或 --turns 2。")
    cli = find_cli()
    if not cli:
        parser.error("请先安装官方 Claude Code。")
    try:
        transport = OrbitTransport(args.base_url, read_key())
        results = measure(
            transport,
            cli,
            turns=args.turns,
            model=args.model,
            long=args.long,
            optimize=not args.plain,
        )
    except Exception:
        sys.exit("未完成测量。请检查客户端版本、槽状态和所用模型。没有自动重试。")
    print(json.dumps([turn.stats for turn in results], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
