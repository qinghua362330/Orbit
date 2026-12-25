"""运行 python3 demo.py 验证本机演示网关的两次 HTTP 请求和工具回传。"""

import json
import sys
from http.client import HTTPConnection, HTTPException


def request(messages=None):
    # 直连固定回环地址，不读取环境代理，也不跟随 HTTP 重定向。
    conn = HTTPConnection("127.0.0.1", 8787, timeout=30)
    try:
        if messages is None:
            conn.request("GET", "/health")
        else:
            tool = {
                "name": "lookup",
                "description": "查询本地模拟订单状态",
                "input_schema": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}},
                    "required": ["id"],
                },
            }
            body = {
                "model": "sonnet",
                "max_tokens": 512,
                "messages": messages,
                "tools": [tool],
            }
            headers = {
                "Content-Type": "application/json",
                "x-api-key": "demo-local-a",
                "anthropic-version": "2023-06-01",
            }
            conn.request("POST", "/v1/messages", json.dumps(body), headers)
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(
                f"演示网关返回 HTTP {response.status}，请检查运行模式与网关日志"
            )
        return json.loads(response.read())
    finally:
        conn.close()


def lookup(args):
    if args != {"id": "42"}:
        raise ValueError("只允许查询模拟订单 42")
    return "订单 42 已发货"


def main():
    if len(sys.argv) != 1:
        raise ValueError("请直接运行 python3 demo.py，不接受地址或密钥参数")
    if request().get("mode") != "demo":
        raise RuntimeError("本机网关未处于 demo 模式，已停止")
    messages = [{"role": "user", "content": "lookup order 42"}]
    print("1. 向本机网关查询订单 42")
    reply = request(messages)
    calls = [b for b in reply["content"] if b["type"] == "tool_use"]
    if (
        reply["stop_reason"] != "tool_use"
        or len(calls) != 1
        or calls[0]["name"] != "lookup"
    ):
        raise ValueError("未收到唯一的 lookup 调用，拒绝执行")
    call = calls[0]
    answer = lookup(call["input"])
    print(f"2. 客户端执行本地 lookup，回传「{answer}」")
    result = {"type": "tool_result", "tool_use_id": call["id"], "content": answer}
    messages.append({"role": "assistant", "content": reply["content"]})
    messages.append({"role": "user", "content": [result]})
    final = request(messages)
    text = "".join(b["text"] for b in final["content"] if b["type"] == "text")
    if final["stop_reason"] != "end_turn" or text != "result: " + answer:
        raise ValueError("模拟上游未回显预期的工具结果")
    print(f"3. 官方 Claude Code 从模拟上游收到「{text}」")


if __name__ == "__main__":
    try:
        main()
    except ConnectionRefusedError:
        sys.exit("连接失败，请先在 127.0.0.1:8787 启动演示网关")
    except (
        OSError,
        HTTPException,
        ValueError,
        RuntimeError,
        KeyError,
        AttributeError,
        TypeError,
    ) as exc:
        sys.exit(f"演示失败，{exc}")
