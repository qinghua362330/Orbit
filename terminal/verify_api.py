"""本机离线验收。仅使用合成文件，不访问模型服务，不读取电脑上的附件。"""

import argparse
import json
import sys
from contextlib import closing
from http.client import HTTPConnection, HTTPException

from client_key import read_key, valid_key
from slot.demo_files import PNG, pdf


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def verify(port, key, *, large=False):
    """Probe only a verified offline slot with a fixed, synthetic request set."""
    require(
        1 <= port <= 65535 and valid_key(key),
        "端口或 Key 无效。",
    )
    receipts = []

    def call(path, body=None, session=None):
        headers = {"X-Api-Key": key, "Content-Type": "application/json"}
        if session:
            headers["X-Session-ID"] = session
        with closing(HTTPConnection("127.0.0.1", port, timeout=90)) as conn:
            data = json.dumps(body).encode() if body is not None else None
            conn.request(
                "POST" if body is not None else "GET", "/v1/" + path, data, headers
            )
            with conn.getresponse() as response:
                require(response.status == 200, f"{path} 返回 HTTP {response.status}。")
                obj = json.loads(response.read())
                sid = response.getheader("X-Session-ID")
                if body is not None:
                    req = response.getheader("X-Request-ID")
                    require(sid and (not session or session == sid), "会话 ID 不匹配。")
                    require(req and req not in receipts, "用量回执缺失或重复。")
                    receipts.append(req)
                return obj, sid

    runtime, _ = call("runtime")
    require(
        runtime.get("mode") == "demo" and runtime.get("state") == "ready",
        "请使用已启动的离线演示槽。本次没有发送模型消息。",
    )
    require(
        "pdf" in runtime.get("capabilities", {}).get("input", []),
        "当前运行版本不支持附件，请先启动新版终端槽。",
    )
    document = pdf(550_000 if large else 0)
    image = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": PNG},
    }
    page = {
        "type": "document",
        "source": {"type": "base64", "media_type": "application/pdf", "data": document},
    }
    data_url = "data:image/png;base64," + PNG
    message, _ = call(
        "messages",
        {
            "model": "sonnet",
            "max_tokens": 4096,
            "messages": [{"role": "user", "content": [image, page]}],
        },
    )
    require(
        message["content"][0]["text"]
        == "offline attachments: [image/png] [application/pdf]",
        "Messages 的图片或 PDF 未到达演示模型。",
    )
    print("✓ Messages 收到 PNG 和 PDF")
    chat, _ = call(
        "chat/completions",
        {
            "model": "sonnet",
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": data_url}}],
                }
            ],
        },
    )
    require(
        chat["choices"][0]["message"]["content"] == "offline attachments: [image/png]",
        "Chat Completions 图片回显不匹配。",
    )
    print("✓ Chat Completions 收到图片")
    schema = {
        "type": "object",
        "properties": {"id": {"type": "string"}},
        "required": ["id"],
        "additionalProperties": False,
    }
    result, _ = call(
        "responses",
        {
            "model": "sonnet",
            "input": "返回演示编号",
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "sample",
                    "schema": schema,
                    "strict": True,
                }
            },
        },
    )
    value = json.loads(result["output"][0]["content"][0]["text"])
    require(isinstance(value.get("id"), str), "Responses 输出不符合 JSON Schema。")
    print("✓ Responses 返回符合要求的 JSON")
    tools = [{"name": "lookup", "input_schema": schema, "strict": True}]
    lookup, sid = call(
        "messages",
        {
            "model": "sonnet",
            "messages": [{"role": "user", "content": "查询本地示例"}],
            "tools": tools,
            "tool_choice": {
                "type": "tool",
                "name": "lookup",
                "disable_parallel_tool_use": True,
            },
        },
    )
    use = lookup["content"][0]
    require(
        use["type"] == "tool_use"
        and use["name"] == "lookup"
        and use["input"] == {"id": "42"},
        "工具选择或参数错误。",
    )
    answer, _ = call(
        "messages",
        {
            "model": "sonnet",
            "tools": tools,
            "tool_choice": {"type": "none"},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": use["id"],
                            "content": "已送达",
                        }
                    ],
                }
            ],
        },
        sid,
    )
    require(
        answer["content"][0]["text"] == "result: 已送达", "工具结果没有回到原会话。"
    )
    print("✓ 指定工具、校验参数、切换为禁用工具并回填同一会话")
    for receipt in receipts:
        report, _ = call(f"usage?request_id={receipt}&limit=1")
        rows = report["recent"]
        require(
            len(rows) == 1 and rows[0]["request_id"] == receipt,
            "用量回执与请求不一致。",
        )
    print(f"✓ 逐笔核对 {len(receipts)} 条演示用量回执")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument(
        "--large", action="store_true", help="额外验证超过 4 MiB 的 PDF"
    )
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("请在本机终端运行，按提示输入演示槽 Key。")
    try:
        verify(
            args.port,
            read_key(),
            large=args.large,
        )
    except RuntimeError as exc:
        sys.exit(str(exc))
    except (
        HTTPException,
        OSError,
        KeyError,
        IndexError,
        ValueError,
        TypeError,
        AttributeError,
    ):
        sys.exit("验证失败，请检查本机面板端口、槽状态和安装版本。")
