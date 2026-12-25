"""Mac → 本机控制台 → 客机 → 模拟上游的端到端计时，仅允许 demo 模式。

在 Mac 运行 python3 -B bench_client.py，在终端隐藏输入本地密钥。
首轮和续聊均从 HTTP 请求发出前计至非空文本增量、message_stop。
p50 取中位数，p95 取最近秩。另一次历史校验只计入用量，不计入延迟样本。
"""

import json
import math
import secrets
import statistics
import sys
import uuid
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from time import perf_counter_ns

from client_key import read_key, valid_key

OPTIONS = {"model": "sonnet", "max_tokens": 512}


class CheckFailed(RuntimeError):
    """只包含本地校验说明，不透传密钥、请求体或上游信息。"""


def _check(ok, message):
    if not ok:
        raise CheckFailed(message)


def _json(port, key, path, method="GET", body=None, status=200):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["x-api-key"] = key
    data = None if body is None else json.dumps(body).encode()
    with closing(HTTPConnection("127.0.0.1", port, timeout=60)) as conn:
        conn.request(method, path, data, headers)
        with conn.getresponse() as response:
            _check(response.status == status, f"控制请求失败，HTTP {response.status}")
            return json.load(response)


def _turn(port, key, sid, prompt, expected):
    headers = {
        "x-api-key": key,
        "x-session-id": sid,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "anthropic-version": "2023-06-01",
    }
    messages = [{"role": "user", "content": prompt}]
    data = json.dumps({**OPTIONS, "stream": True, "messages": messages}).encode()
    first = stop = reason = None
    parts = []
    with closing(HTTPConnection("127.0.0.1", port, timeout=60)) as conn:
        start = perf_counter_ns()
        conn.request("POST", "/v1/messages", data, headers)
        with conn.getresponse() as response:
            _check(response.status == 200, f"推理请求失败，HTTP {response.status}")
            _check(
                response.headers.get_content_type() == "text/event-stream", "未收到 SSE"
            )
            _check(response.getheader("x-session-id") == sid, "会话 ID 不匹配")
            for line in response:
                if not line.startswith(b"data:"):
                    continue
                received = perf_counter_ns()
                event = json.loads(line[5:])
                kind = event["type"]
                delta = event.get("delta", {})
                if kind == "content_block_delta" and delta.get("type") == "text_delta":
                    if delta["text"] and first is None:
                        first = received
                    parts.append(delta["text"])
                elif kind == "message_delta":
                    reason = delta["stop_reason"]
                elif kind == "message_stop":
                    stop = received
                    break
                elif kind == "error":
                    raise CheckFailed("网关返回了 SSE 错误")
    _check(
        first is not None and stop is not None and reason == "end_turn", "SSE 不完整"
    )
    _check("".join(parts) == expected, "回显或会话历史与预期不符")
    return {
        "first_text_ms": round((first - start) / 1e6, 3),
        "complete_ms": round((stop - start) / 1e6, 3),
    }


def _run(port, key, rounds):
    _check(type(port) is int and 0 < port <= 65535, "端口无效")
    _check(type(rounds) is int and rounds >= 1, "续聊次数必须是正整数")
    _check(
        valid_key(key),
        "本地密钥无效",
    )
    _check(_json(port, None, "/healthz").get("ok") is True, "目标并非本机控制台")
    _check(
        _json(port, key, "/v1/runtime").get("mode") == "demo",
        "仅允许在 demo 模式下测试",
    )
    start = perf_counter_ns()
    created = _json(port, key, "/v1/sessions", "POST", OPTIONS, 201)
    warm_ms = round((perf_counter_ns() - start) / 1e6, 3)
    sid = created["id"]
    _check(str(uuid.UUID(sid)) == sid, "未获得有效的测试会话 ID")
    try:
        _check(created["warm"] and created["turns"] == 0, "会话未正常预热")
        nonce = secrets.token_hex(8)
        prompts = [f"{nonce}-{i:04d}" for i in range(rounds + 1)]
        timings = [_turn(port, key, sid, s, "echo: " + s) for s in prompts]
        _turn(port, key, sid, "history?", "\n".join([*prompts, "history?"]))
        totals = _json(port, key, "/v1/usage?session=" + sid)["totals"]
        _check(totals["requests"] == rounds + 2, "测试会话的请求次数不匹配")
        _check(totals["reused"] == rounds + 2, "测试期间未持续复用已预热的 CLI")
        _check(not totals["errors"] and not totals["cancelled"], "存在错误或取消记录")
        summary = {"n": rounds, "p50": {}, "p95": {}}
        for name in timings[0]:
            values = sorted(row[name] for row in timings[1:])
            summary["p50"][name] = round(statistics.median(values), 3)
            summary["p95"][name] = values[math.ceil(rounds * 0.95) - 1]
        return {
            "mode": "demo",
            "prewarm_ms": warm_ms,
            "first": timings[0],
            "followups": summary,
            "requests": totals["requests"],
            "reused": totals["reused"],
            "history_verified": True,
        }
    finally:
        released = _json(port, key, "/v1/sessions/" + sid, "DELETE")
        _check(released.get("released") is True, "未能释放测试会话")


def measure(port, key, rounds=20):
    """返回可直接序列化的计时数据。仅连接 127.0.0.1，不读取代理配置。"""
    try:
        return _run(port, key, rounds)
    except (HTTPException, OSError, ValueError, TypeError, AttributeError, KeyError):
        raise CheckFailed(
            "连接失败或返回格式不兼容，请检查本机控制台和演示虚拟机"
        ) from None


if __name__ == "__main__":
    if len(sys.argv) != 1 or not sys.stdin.isatty():
        sys.exit("请在交互式终端直接运行 python3 -B bench_client.py")
    try:
        print(json.dumps(measure(8787, read_key()), indent=2))
    except RuntimeError as exc:
        sys.exit(str(exc))
