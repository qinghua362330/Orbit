"""演示槽的两轮 API 验证。只访问本机，只在离线演示槽发送模型消息。"""

import argparse
import http.client
import json
import sys
from contextlib import closing

from client_key import read_key, valid_key


def demo(port, key):
    if not (1 <= port <= 65535 and valid_key(key)):
        raise RuntimeError("端口或槽位 Key 无效。")

    def request(path, data=None, session=None):
        headers = {"x-api-key": key, "Content-Type": "application/json"}
        if session:
            headers["X-Session-ID"] = session
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=60)) as conn:
            body = None if data is None else json.dumps(data)
            conn.request("GET" if body is None else "POST", path, body, headers)
            with conn.getresponse() as reply:
                result = json.loads(reply.read())
                if reply.status >= 400:
                    raise RuntimeError(
                        f"接口返回 {reply.status}，请检查槽状态和本地 Key。"
                    )
                return result, reply.getheader("X-Session-ID")

    runtime, _ = request("/v1/runtime")
    if runtime.get("mode") != "demo" or runtime.get("state") != "ready":
        raise RuntimeError("请先启动离线演示槽，并使用该槽的 Key。")
    session = None
    for text, expected in [("你好", "echo: 你好"), ("history?", "你好\nhistory?")]:
        response, current = request(
            "/v1/messages",
            {
                "model": "sonnet",
                "max_tokens": 4096,
                "messages": [{"role": "user", "content": text}],
            },
            session,
        )
        if not current or (session and current != session):
            raise RuntimeError("会话 ID 不一致。")
        session = current
        answer = response["content"][0]["text"]
        if answer != expected:
            raise RuntimeError("演示回复或会话历史与预期不一致。")
        print("回复", answer)
        print("模拟用量", response["usage"])
    return session


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8787)
    opts = parser.parse_args()
    if not sys.stdin.isatty() or not 1 <= opts.port <= 65535:
        parser.error("请在本机终端运行，并指定有效端口。")
    try:
        demo(opts.port, read_key())
    except RuntimeError as exc:
        sys.exit(str(exc))
    except (
        http.client.HTTPException,
        OSError,
        KeyError,
        ValueError,
        TypeError,
        IndexError,
    ):
        sys.exit("本机接口未响应或数据格式异常，请确认已启动终端槽版本。")
