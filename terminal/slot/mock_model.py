"""离线测试上游。只监听本机，不使用密钥，不连接外部模型。"""

import hashlib
import json
import re
import threading
import uuid
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content


def _text(content):
    return "".join(b["text"] for b in _blocks(content) if b["type"] == "text")


def _visible_input(blocks):
    # Skip only consecutive leading reminder tags added by the outer CLI.
    value = _text(blocks)
    pos = 0
    while value.startswith("<system-reminder>", pos):
        end = value.find("</system-reminder>", pos + len("<system-reminder>"))
        if end < 0:
            break
        pos = end + len("</system-reminder>")
        while pos < len(value) and value[pos].isspace():
            pos += 1
    return value[pos:] or value


def _sample(schema, depth=0):
    """Clearly synthetic values for the offline schema demo, never real inference."""
    if not isinstance(schema, dict) or depth > 8:
        return None
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return schema["enum"][0]
    if "default" in schema:
        return schema["default"]
    for key in ("anyOf", "oneOf"):
        if schema.get(key):
            return _sample(schema[key][0], depth + 1)
    typ = schema.get("type")
    if isinstance(typ, list) and typ:
        typ = typ[0]
    if typ == "object" or "properties" in schema:
        return {
            k: _sample(v, depth + 1) for k, v in schema.get("properties", {}).items()
        }
    if typ == "array":
        return []
    if typ == "boolean":
        return True
    if typ in ("integer", "number"):
        return schema.get("minimum", 42)
    if typ == "string":
        return "offline"
    return None


def _labels(blocks):
    # Do not echo the CLI's automatic guest image paths in the demo.
    labels = []
    for item in _blocks(blocks):
        if item["type"] in ("image", "document"):
            mime = item["source"].get("media_type", "document")
            labels.append("[" + mime + "]")
    return labels


def _tool_text(content):
    # Only for the deterministic echo model. The production relay preserves
    # the full result, including user text that resembles a system tag.
    blocks = _blocks(content)
    images = any(b["type"] == "image" for b in blocks)
    text = "".join(
        b["text"]
        for b in blocks
        if b["type"] == "text"
        and not (images and b["text"].strip().startswith("[Image source: /"))
    )
    value, marker, trailer = text.rpartition("\n<system-reminder>")
    if marker and re.fullmatch(
        r"\s*<total_tokens>[0-9]+ tokens left</total_tokens>\s*</system-reminder>\s*",
        trailer,
    ):
        return value
    return text


def _reply(body):
    users = [_blocks(m["content"]) for m in body["messages"] if m["role"] == "user"]
    results = [
        " ".join(x for x in (_tool_text(b["content"]), *_labels(b["content"])) if x)
        for b in users[-1]
        if b["type"] == "tool_result"
    ]
    texts = [_visible_input(blocks) for blocks in users]
    prompt = texts[-1]
    choice = body.get("tool_choice") or {"type": "auto"}
    candidates = [
        t for t in body.get("tools", []) if t.get("name", "").startswith("mcp__slot__")
    ]
    if choice["type"] == "tool":
        candidates = [t for t in candidates if t["name"] == choice["name"]]
    # Natural-language prompts can mention a tool without requesting it.
    # Only the specific demo commands and fixtures may auto-select a tool.
    if choice["type"] == "auto":
        demo = "mcp__slot__mcp__slotdemo__lookup"
        if "slot-local-probe lookup order 42 using mcp__slotdemo__lookup." in prompt:
            candidates = [t for t in candidates if t["name"] == demo]
        elif (
            prompt.strip()
            == "现在必须调用一次 lookup 工具查询上一轮给出的订单号。收到结果后只回复原始回执码。"
        ):
            candidates = [t for t in candidates if t["name"] == "mcp__slot__lookup"]
        elif (
            prompt.strip()
            not in {"lookup", "lookup order 42", "lookup using SSE", "lookup batch"}
            or len(candidates) != 1
            or candidates[0]["name"]
            not in {
                "mcp__slot__lookup",
                "mcp__slot__order_status",
                "mcp__slot__get_order",
                "mcp__slot__mcp__client__lookup",
            }
        ):
            candidates = []
    tool = candidates[0] if candidates and choice["type"] != "none" else None
    fmt = (body.get("output_config") or {}).get("format")
    if tool and (choice["type"] in ("tool", "any") or not results):
        used = {
            b["id"]
            for m in body["messages"]
            if m["role"] == "assistant"
            for b in _blocks(m["content"])
            if b["type"] == "tool_use"
        }
        call_id = "toolu_probe"
        index = 1
        while call_id in used:
            index += 1
            call_id = f"toolu_probe_{index}"
        block = {"type": "tool_use", "id": call_id, "name": tool["name"], "input": {}}
        args = {"id": "42"}
        if tool.get("strict"):
            args = _sample(tool["input_schema"])
            if isinstance(args, dict) and args.get("id") == "offline":
                args["id"] = "42"
        raw = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
        mid = len(raw) // 2
        deltas = [
            {"type": "input_json_delta", "partial_json": s}
            for s in (raw[:mid], raw[mid:])
        ]
        return block, deltas, "tool_use"
    if fmt:
        text = json.dumps(
            _sample(fmt["schema"]), ensure_ascii=False, separators=(",", ":")
        )
    elif results:
        text = "result: " + "\n".join(results)
    elif "history?" in prompt:
        text = "\n".join(
            " ".join(_labels(b)) if _labels(b) else v
            for b, v in zip(users, texts, strict=True)
            if v or _labels(b)
        )
    elif _labels(users[-1]):
        text = "offline attachments: " + " ".join(_labels(users[-1]))
    else:
        text = "echo: " + prompt
    reason = "end_turn"
    mid = len(text) // 2
    deltas = [{"type": "text_delta", "text": s} for s in (text[:mid], text[mid:])]
    return {"type": "text", "text": ""}, deltas, reason


def _stop(text, body):
    return min(
        (s for s in body.get("stop_sequences", []) if s in text),
        key=text.index,
        default=None,
    )


def _encode(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _units(data):
    return (len(data) + 3) // 4


class _SimulatedCache:
    """仅供本机演示的前缀计数，不代表真实分词、命中或费用。

    每 4 个 UTF-8 字节算 1 单位，分别向上取整。模型和工具配置的紧凑
    JSON 始终记作未缓存输入。每条非空 user/assistant 消息按角色和内容
    的紧凑 JSON 计数，忽略 CLI 的 cache_control 标记及环境系统消息。
    从头逐条匹配本实例此前收到的完整请求前缀，最长命中计读取，其余计
    写入。回复仅在客户端下轮作为历史输入时进入缓存。输出按各内容块的
    文本或工具参数计数。只保留最近 1024 个请求摘要，不保留原文。
    """

    def __init__(self):
        self._keys = OrderedDict()
        self._lock = threading.Lock()

    def usage(self, body, batch):
        tools = [
            {k: v for k, v in t.items() if k != "cache_control"}
            for t in body.get("tools", [])
        ]
        config = _encode([body["model"], tools])
        # 用户标识若存在，仅用来隔离缓存命名空间，不计入输入。
        scope = (body.get("metadata") or {}).get("user_id")
        prefix = hashlib.sha256(config + b"\0" + _encode(scope))
        total = read = 0
        for message in body["messages"]:
            role = message["role"]
            if role not in ("user", "assistant"):
                continue
            blocks = [
                {k: v for k, v in block.items() if k != "cache_control"}
                for block in _blocks(message["content"])
            ]
            raw = _encode([role, blocks])
            prefix.update(b"\0")
            prefix.update(raw)
            if not any(b.get("type") != "text" or b.get("text") for b in blocks):
                continue
            total += _units(raw)
            with self._lock:
                if prefix.digest() in self._keys:
                    read = total
        if total:
            key = prefix.digest()
            with self._lock:
                self._keys[key] = None
                self._keys.move_to_end(key)
                if len(self._keys) > 1024:
                    self._keys.popitem(last=False)

        output = 0
        for _, deltas in batch:
            chunk = "".join(d.get("text", d.get("partial_json", "")) for d in deltas)
            output += _units(chunk.encode("utf-8"))
        return {
            "input_tokens": _units(config),
            "cache_read_input_tokens": read,
            "cache_creation_input_tokens": total - read,
            "output_tokens": output,
        }


class _MockHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path.partition("?")[0] != "/v1/messages":
            return self.send_error(404)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 48 * 1024 * 1024:
                return self.send_error(413)
            body = json.loads(self.rfile.read(size))
            block, deltas, reason = _reply(body)
            model = body["model"]
            batch = [(block, deltas)]
            if (
                reason == "tool_use"
                and not body.get("tool_choice", {}).get("disable_parallel_tool_use")
                and _visible_input(
                    next(
                        m["content"]
                        for m in reversed(body["messages"])
                        if m["role"] == "user"
                    )
                ).strip()
                == "lookup batch"
            ):
                batch += [
                    (
                        {"type": "text", "text": ""},
                        [{"type": "text_delta", "text": "中间说明"}],
                    ),
                    (
                        {**block, "id": block["id"] + "_b"},
                        [{"type": "input_json_delta", "partial_json": '{"id":"43"}'}],
                    ),
                ]
            matched = None
            if reason == "end_turn" and block["type"] == "text":
                text = "".join(d.get("text", "") for d in deltas)
                matched = _stop(text, body)
                if matched:
                    reason = "stop_sequence"
                    batch = [
                        (
                            block,
                            [
                                {
                                    "type": "text_delta",
                                    "text": text[: text.index(matched)],
                                }
                            ],
                        )
                    ]
            usage = {"input_tokens": 10, "output_tokens": 3}
            cache = getattr(self.server, "sim_cache", None)
            if cache is not None:
                usage = cache.usage(body, batch)
        except (KeyError, TypeError, IndexError, ValueError, AttributeError):
            return self.send_error(400)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        def emit(kind, **data):
            raw = json.dumps(dict(type=kind, **data), ensure_ascii=False)
            self.wfile.write(f"event: {kind}\ndata: {raw}\n\n".encode())
            self.wfile.flush()

        try:
            message = {
                "id": "msg_" + uuid.uuid4().hex,
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": model,
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {**usage, "output_tokens": 0},
            }
            emit("message_start", message=message)
            for i, (b, ds) in enumerate(batch):
                emit("content_block_start", index=i, content_block=b)
                for delta in ds:
                    emit("content_block_delta", index=i, delta=delta)
                emit("content_block_stop", index=i)
            emit(
                "message_delta",
                delta={"stop_reason": reason, "stop_sequence": matched},
                usage=usage,
            )
            emit("message_stop")
        except (BrokenPipeError, ConnectionResetError):
            pass


def start_mock(*, simulate_cache=False) -> ThreadingHTTPServer:
    """返回已启动的本地测试服务，用完依次调用 shutdown() 和 server_close()。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
    server.sim_cache = _SimulatedCache() if simulate_cache else None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
