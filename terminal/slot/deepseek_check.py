"""由网关经用户明确确认后调用。只请求本机，最多三次 POST，不自动重试。"""

import json
import secrets
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from time import perf_counter

_TOOL = {
    "name": "lookup",
    "description": "查询指定订单号的测试回执，返回原始回执码。",
    "input_schema": {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
        "additionalProperties": False,
    },
}


class _CheckFailed(Exception):
    """消息仅使用检查器自身的固定文本或数字状态码。"""


def _stream(response, start):
    first = reason = active = None
    blocks = []
    size = 0
    for line in response:
        arrived = perf_counter()
        size += len(line)
        if size > 2_000_000 or arrived - start > 200:
            raise _CheckFailed("响应超限")
        if not line.startswith(b"data:"):
            continue
        event = json.loads(line[5:])
        kind = event["type"]
        if kind == "error":
            raise _CheckFailed("网关报告流式错误")
        if kind == "content_block_start":
            if active is not None or event["index"] != len(blocks):
                raise _CheckFailed("内容顺序异常")
            active = event["content_block"]
            fragments = []
            if active["type"] == "text" and active.get("text"):
                first = first or arrived
        elif kind == "content_block_delta":
            if active is None or event["index"] != len(blocks):
                raise _CheckFailed("流式增量异常")
            delta = event["delta"]
            if active["type"] == "text" and delta["type"] == "text_delta":
                if delta["text"]:
                    first = first or arrived
                    fragments.append(delta["text"])
            elif active["type"] == "tool_use" and delta["type"] == "input_json_delta":
                fragments.append(delta["partial_json"])
            else:
                raise _CheckFailed("未知增量格式")
        elif kind == "content_block_stop":
            if active is None or event["index"] != len(blocks):
                raise _CheckFailed("内容块不完整")
            if active["type"] == "text":
                active["text"] = active.get("text", "") + "".join(fragments)
            elif active["type"] == "tool_use":
                if fragments:
                    active["input"] = json.loads("".join(fragments))
            else:
                raise _CheckFailed("不支持的内容块")
            blocks.append(active)
            active = None
        elif kind == "message_delta":
            reason = event["delta"].get("stop_reason") or reason
        elif kind == "message_stop":
            if active is not None or not reason or not blocks:
                break
            return blocks, reason, first, arrived
    raise _CheckFailed("响应不完整")


def run(port, local_key, model="deepseek-flash", *, printer=print) -> bool:
    """使用网关本地访问令牌。返回通过与否，不输出密钥、消息或底层报错。"""
    history = []
    headers = {
        "x-api-key": local_key,
        "Content-Type": "application/json",
        "anthropic-version": "2023-06-01",
    }

    def turn(label, content):
        history.append({"role": "user", "content": content})
        payload = json.dumps(
            {
                "model": model,
                "max_tokens": 512,
                "stream": True,
                "messages": history,
                "tools": [_TOOL],
            }
        ).encode()
        with closing(HTTPConnection("127.0.0.1", port, timeout=190)) as conn:
            start = perf_counter()
            conn.request("POST", "/v1/messages", payload, headers)
            with conn.getresponse() as response:
                if response.status != 200:
                    raise _CheckFailed(f"网关 HTTP {response.status}")
                if response.headers.get_content_type() != "text/event-stream":
                    raise _CheckFailed("未收到流式响应")
                blocks, reason, first, stop = _stream(response, start)
        first_ms = f"{(first - start) * 1000:.0f} ms" if first else "无文本"
        printer(
            f"{label}  首字 {first_ms}  完整 {(stop - start) * 1000:.0f} ms", flush=True
        )
        history.append({"role": "assistant", "content": blocks})
        calls = [b for b in blocks if b["type"] == "tool_use"]
        text = "".join(b["text"] for b in blocks if b["type"] == "text")
        return reason, calls, text

    try:
        if type(port) is not int or not 1 <= port <= 65535:
            raise _CheckFailed("本机端口无效")
        tag = secrets.token_hex(4)
        reason, calls, text = turn(
            "首轮",
            f"测试编号 {tag}。请记住本轮订单号是字符串 42。现在不要调用工具，只回复 OK。",
        )
        if reason != "end_turn" or calls or not text.strip():
            raise _CheckFailed("首次文本对话未完成")
        reason, calls, _ = turn(
            "续聊",
            "现在必须调用一次 lookup 工具查询上一轮给出的订单号。收到结果后只回复原始回执码。",
        )
        if (
            reason != "tool_use"
            or len(calls) != 1
            or calls[0].get("name") != "lookup"
            or not isinstance(calls[0].get("id"), str)
            or not calls[0]["id"]
            or calls[0].get("input") != {"id": "42"}
        ):
            raise _CheckFailed("未收到预期的单次工具调用")
        # 不执行模型提供的命令。回执只能通过本次模拟工具结果获取。
        receipt = "OK-" + secrets.token_hex(6)
        result = {
            "type": "tool_result",
            "tool_use_id": calls[0]["id"],
            "content": receipt,
        }
        reason, calls, text = turn("回传", [result])
        if reason != "end_turn" or calls or receipt not in text:
            raise _CheckFailed("未确认工具回执")
    except _CheckFailed as error:
        printer(f"自检未通过，{error}。已停止，不重试。", flush=True)
        return False
    except (
        OSError,
        HTTPException,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
    ):
        printer("自检未通过，连接异常或响应格式不正确。已停止，不重试。", flush=True)
        return False
    printer("自检通过，同一会话续聊、工具参数和回执均已验证。", flush=True)
    return True
