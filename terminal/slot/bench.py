"""离线回环基准。运行 python3 -B bench.py，标准输出为 JSON。

只计每次 HTTP 请求开始至收到首个非空文本增量、完整 message_stop 的耗时。
首轮、同一会话六轮续聊、六个独立新会话均串行运行，不计网关启动和清理。
"""

import json
import platform
import statistics
from contextlib import ExitStack, closing
from http.client import HTTPConnection
from time import perf_counter_ns

from gateway import start_gateway
from mock_model import start_mock

HEADERS = {"x-api-key": "bench", "Content-Type": "application/json"}


def control(port, path, method="GET"):
    with closing(HTTPConnection("127.0.0.1", port, timeout=30)) as conn:
        conn.request(method, path, headers=HEADERS)
        with conn.getresponse() as response:
            body = json.load(response)
            if response.status != 200:
                raise RuntimeError(f"{path} HTTP {response.status}: {body}")
            return body


def turn(port, history, prompt, expected=None):
    history.append({"role": "user", "content": prompt})
    payload = json.dumps(
        {"model": "sonnet", "max_tokens": 512, "stream": True, "messages": history}
    ).encode()
    first = stop = reason = None
    chunks = []
    with closing(HTTPConnection("127.0.0.1", port, timeout=60)) as conn:
        start = perf_counter_ns()
        conn.request("POST", "/v1/messages", payload, HEADERS)
        with conn.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}: {response.read(512)!r}")
            if response.headers.get_content_type() != "text/event-stream":
                raise RuntimeError("Expected an SSE response")
            for line in response:
                if not line.startswith(b"data:"):
                    continue
                arrived = perf_counter_ns()
                event = json.loads(line[5:])
                kind = event["type"]
                delta = event.get("delta", {})
                if kind == "content_block_delta" and delta["type"] == "text_delta":
                    if delta["text"] and first is None:
                        first = arrived
                    chunks.append(delta["text"])
                elif kind == "message_delta":
                    reason = delta["stop_reason"]
                elif kind == "message_stop":
                    stop = arrived
                    break
                elif kind == "error":
                    raise RuntimeError(event["error"])
    if first is None or stop is None or reason != "end_turn":
        raise RuntimeError("Incomplete text stream")
    answer = "".join(chunks)
    if answer != (expected if expected is not None else "echo: " + prompt):
        raise RuntimeError(f"Unexpected reply for {prompt!r}: {answer!r}")
    history.append({"role": "assistant", "content": answer})
    return {
        "first_text_ms": round((first - start) / 1e6, 3),
        "complete_ms": round((stop - start) / 1e6, 3),
    }


def summary(samples):
    return {
        "n": len(samples),
        "median": {
            field: round(statistics.median(s[field] for s in samples), 3)
            for field in samples[0]
        },
        "samples": samples,
    }


def benchmark():
    with ExitStack() as cleanup:
        mock = start_mock()
        cleanup.callback(mock.server_close)
        cleanup.callback(mock.shutdown)
        gateway = start_gateway(
            {"bench": "dummy"}, port=0, base_url=f"http://127.0.0.1:{mock.server_port}"
        )
        cleanup.callback(gateway.server_close)
        cleanup.callback(gateway.shutdown)
        port = gateway.server_port
        if control(port, "/health").get("mode") != "demo":
            raise RuntimeError("Benchmark requires an offline mock")

        def slots():
            return {s["id"] for s in control(port, "/v1/slots")["data"]}

        history = []
        first = turn(port, history, "same-0")
        (original,) = slots()
        followups = [turn(port, history, f"same-{i}") for i in range(1, 7)]
        if slots() != {original}:
            raise RuntimeError("Follow-ups changed the slot ID")
        isolated = []
        seen = {original}
        for i in range(1, 7):
            isolated.append(turn(port, [], f"solo-{i}"))
            (new,) = slots() - {original}
            if new in seen:
                raise RuntimeError("New session reused an existing slot ID")
            seen.add(new)
            control(port, f"/v1/slots/{new}", "DELETE")

        # 不计时的独立检查，要求模型看到所有续聊内容且不混入其他会话。
        previous = [m["content"] for m in history if m["role"] == "user"]
        turn(port, history, "history?", "\n".join([*previous, "history?"]))
        return {
            "mode": "offline-loopback",
            "platform": f"{platform.system()} {platform.machine()}",
            "python": platform.python_version(),
            "history_verified": True,
            "first": first,
            "followups": summary(followups),
            "isolated": summary(isolated),
        }


if __name__ == "__main__":
    print(json.dumps(benchmark(), indent=2))
