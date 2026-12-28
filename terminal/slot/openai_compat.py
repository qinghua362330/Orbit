"""Translate Chat Completions and Responses to and from Claude Messages.

One adapter belongs to exactly one HTTP request. Public tool IDs come from the
gateway. This layer never accepts filenames, shell commands or credentials as
execution directives and never stores previous conversations.
"""

import json
import time
import uuid

from openai_input import (
    expand_namespaces,
    legacy_chat,
    normalize_format,
    normalize_request,
    normalize_schema,
)
from openai_web import WebCalls, annotations, web_name

__all__ = ["Adapter", "normalize_format", "normalize_schema"]


def _id(prefix):
    return prefix + uuid.uuid4().hex


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _usage(usage, chat):
    cached = usage.get("cache_read_input_tokens", 0)
    written = usage.get("cache_creation_input_tokens", 0)
    details = {"cached_tokens": cached}
    if written:
        details["cache_write_tokens"] = written
    incoming = usage.get("input_tokens", 0) + cached + written
    outgoing = usage.get("output_tokens", 0)
    details_out = usage.get("output_tokens_details") or {}
    thinking = (
        details_out.get("thinking_tokens") if isinstance(details_out, dict) else None
    )
    if type(thinking) is not int or not 0 <= thinking <= outgoing:
        thinking = None
    if chat:
        return {
            **(
                {"completion_tokens_details": {"reasoning_tokens": thinking}}
                if thinking
                else {}
            ),
            "prompt_tokens": incoming,
            "completion_tokens": outgoing,
            "total_tokens": incoming + outgoing,
            **({"prompt_tokens_details": details} if cached or written else {}),
        }
    return {
        "input_tokens": incoming,
        "output_tokens": outgoing,
        "total_tokens": incoming + outgoing,
        "input_tokens_details": details,
        # The Responses SDK requires this integer even for providers
        # without a breakdown. It is a subset, never added to total_tokens.
        "output_tokens_details": {"reasoning_tokens": thinking or 0},
    }


def _finish(reason, *, legacy=False):
    return {
        "tool_use": "function_call" if legacy else "tool_calls",
        "max_tokens": "length",
        "refusal": "content_filter",
    }.get(reason, "stop")


def _response_text(body):
    """Echo the effective Responses format even when a caller used an alias."""
    settings = body.get("text") or {}
    fmt = (
        settings.get("format")
        or body.get("response_format")
        or body.get("output_format")
        or (body.get("output_config") or {}).get("format")
        or {"type": "text"}
    )
    if fmt.get("type") == "json_schema":
        spec = fmt.get("json_schema", fmt)
        if "schema" not in spec:
            spec = {"schema": spec}
        fmt = {**spec, "name": spec.get("name") or "response", "type": "json_schema"}
    return {**settings, "format": fmt}


def _chat_call(block, args):
    return {
        "id": block["id"],
        "type": "function",
        "function": {"name": block["name"], "arguments": args},
    }


def _join_text(blocks, *, chat):
    """Join visible text, keeping citation spans relative to the joined text."""
    pieces, refs = [], []
    offset = 0
    for block in blocks:
        if block["type"] != "text":
            continue
        pieces.append(block["text"])
        end = offset + len(block["text"])
        refs.extend(annotations(block.get("citations"), offset, end, chat=chat))
        offset = end
    return "".join(pieces), refs


def _response_item(block, complete):
    status = "completed" if complete else "in_progress"
    if block["type"] == "tool_use":
        return {
            "type": "function_call",
            "id": _id("fc_"),
            "call_id": block["id"],
            "name": block["name"],
            "arguments": _encode(block["input"]) if complete else "",
            "status": status,
        }
    content = (
        [
            {
                "type": "output_text",
                "annotations": annotations(
                    block.get("citations"), 0, len(block["text"])
                ),
                "text": block["text"],
            }
        ]
        if complete
        else []
    )
    return {
        "id": _id("msg_"),
        "type": "message",
        "role": "assistant",
        "status": status,
        "content": content,
    }


class Adapter:
    """Convert one HTTP request plus its final response or SSE sequence."""

    def __init__(self, path, body, *, echo_catalog=True):
        if path not in ("/v1/chat/completions", "/v1/responses"):
            raise ValueError("Unknown endpoint")
        if not isinstance(body, dict):
            raise TypeError("Expected an object")
        self.chat = path == "/v1/chat/completions"
        self.echo_catalog = echo_catalog
        translated, self.aliases = (body, {}) if self.chat else expand_namespaces(body)
        self.body, self.declared_tools = normalize_request(translated, self.chat)
        self.legacy_call_id = (
            f"call_fn_{len(body['messages'])}"
            if self.chat and legacy_chat(body)
            else None
        )
        self.model = self.body["model"]
        self.created = int(time.time())
        self.id = _id("chatcmpl-" if self.chat else "resp_")
        self.original = body
        self.sequence = 0
        self.usage = {}
        self.stop = None
        self.outputs = []
        self.web = WebCalls(self.outputs, body.get("include"))
        self.indices = {}
        self.tool_indices = {}
        self.fragments = {}
        self.empty_arguments = set()
        self.text_length = 0
        self.text_start = 0
        self.citations = {}
        self.structured = "format" in self.body.get("output_config", {})
        # The gateway already holds these events until contract validation.
        # Keep only references until the stop reason distinguishes a tool
        # preamble from the final JSON answer.
        self.staged = [] if self.structured else None
        self.joined_refs = None

    def _item(self, block, complete):
        item = _response_item(block, complete)
        if item.get("name") in self.aliases:
            item["namespace"], item["name"] = self.aliases[item["name"]]
        if self.structured and item["type"] == "message":
            if complete and self.stop in ("max_tokens", "refusal"):
                item["status"] = "incomplete"
            # SDK parsers must not try to read a tool preamble or a partial
            # response as a final, schema-validated answer.
            if self.stop in ("tool_use", "max_tokens", "refusal"):
                item["phase"] = "commentary"
            if complete and self.joined_refs is not None:
                item["content"][0]["annotations"] = self.joined_refs
        return item

    def _joined_block(self, blocks):
        # Responses SDKs parse each output_text separately. One validated JSON
        # document must therefore occupy a single output item.
        text, self.joined_refs = _join_text(blocks, chat=False)
        return {"type": "text", "text": text}

    def _project(self, blocks):
        if not self.structured:
            return blocks
        if self.stop == "tool_use":
            # Chat has no commentary phase. Its SDK attempts to parse any
            # nonempty content as JSON before dispatching the tool calls.
            if self.chat:
                return [b for b in blocks if b["type"] != "text"]
        elif not self.chat and sum(b["type"] == "text" for b in blocks) > 1:
            actions = [b for b in blocks if b["type"] != "text"]
            return [*actions, self._joined_block(blocks)]
        return blocks

    def _choice(self):
        # Responses clients expect required/function, even if a caller used
        # the Messages spelling any/tool or the shorthand string name.
        original = self.original.get("tool_choice")
        spec = self.body.get("tool_choice", {"type": "auto"})
        mode = "required" if spec["type"] == "any" else spec["type"]
        if isinstance(original, dict) and original.get("type") == "allowed_tools":
            return {**original, "mode": mode}
        if mode != "tool":
            return mode
        name = spec["name"]
        if name in self.aliases:
            namespace, public = self.aliases[name]
            return {"type": "function", "namespace": namespace, "name": public}
        if any(t["name"] == name and "type" in t for t in self.body["tools"]):
            if isinstance(original, dict) and original.get("type") in (
                "web_search_preview",
                "web_search_preview_2025_03_11",
            ):
                return original
            # The Responses SDK accepts web_search in a hosted tool list,
            # but its single-tool selector only knows the preview aliases.
            kind = next(
                t["type"]
                for t in self.original["tools"]
                if web_name(t.get("type")) == name
            )
            return {
                "type": "allowed_tools",
                "mode": "required",
                "tools": [{"type": kind}],
            }
        return {"type": "function", "name": name}

    def _envelope(self, output, finished):
        incomplete = (
            {"max_tokens": "max_output_tokens", "refusal": "content_filter"}.get(
                self.stop
            )
            if finished
            else None
        )
        status = (
            "incomplete" if incomplete else ("completed" if finished else "in_progress")
        )
        response = {
            "id": self.id,
            "object": "response",
            "created_at": self.created,
            "status": status,
            "model": self.model,
            "output": output,
        }
        if finished:
            response["usage"] = _usage(self.usage, False)
        if incomplete:
            response["incomplete_details"] = {"reason": incomplete}
        # Follow the upstream envelope for plain text. Preserve caller
        # options and tool catalogs needed by the SDK on continuation.
        for key in (
            "instructions",
            "reasoning",
            "metadata",
            "store",
            "parallel_tool_calls",
        ):
            if self.original.get(key) is not None:
                response[key] = self.original[key]
        for key in ("temperature", "top_p"):
            if self.original.get(key) is not None:
                response[key] = self.body[key]
        if "max_output_tokens" in self.original:
            response["max_output_tokens"] = self.body["max_tokens"]
        if self.structured or any(
            key in self.original for key in ("text", "response_format", "output_format")
        ):
            response["text"] = _response_text(self.original)
        if self.echo_catalog and (
            "tools" in self.original or "tool_choice" in self.original
        ):
            response["tools"] = self.original.get("tools") or []
            response["tool_choice"] = self._choice()
        return response

    def _legacy_function(self, call):
        function = call["function"]
        name = function["name"]
        choice = self.body.get("tool_choice") or {}
        if (
            not any(t["name"] == name for t in self.body.get("tools", ()))
            or choice.get("type") == "none"
            or (choice.get("type") == "tool" and choice["name"] != name)
        ):
            raise ValueError("Unexpected legacy function call")
        return function

    def response(self, message):
        self.usage = message.get("usage") or {}
        self.stop = message.get("stop_reason")
        blocks = self._project(message["content"])
        if not self.chat:
            for block in blocks:
                if block["type"] in ("text", "tool_use"):
                    self.outputs.append(self._item(block, True))
                else:
                    self.web.record(block)
            self.web.finish()
            return self._envelope(self.outputs, True)
        content, refs = _join_text(blocks, chat=True)
        calls = [
            _chat_call(b, _encode(b["input"]))
            for b in blocks
            if b["type"] == "tool_use"
        ]
        reply = {
            "role": "assistant",
            "content": content if content or not calls else None,
        }
        if calls and self.legacy_call_id:
            if len(calls) != 1:
                raise ValueError("Expected one legacy function call")
            reply["function_call"] = self._legacy_function(calls[0])
        elif calls:
            reply["tool_calls"] = calls
        if refs:
            reply["annotations"] = refs
        if self.stop == "refusal":
            if not content:
                reply["refusal"] = "Request declined by the model."
            elif self.structured:
                reply["content"] = None
                reply["refusal"] = content
        return {
            "id": self.id,
            "object": "chat.completion",
            "created": self.created,
            "model": self.model,
            "choices": [
                {
                    "index": 0,
                    "message": reply,
                    "finish_reason": _finish(
                        self.stop, legacy=bool(self.legacy_call_id)
                    ),
                }
            ],
            "usage": _usage(self.usage, True),
        }

    def _project_events(self, events):
        texts = {
            e["index"]: e["content_block"]
            for e in events
            if e["type"] == "content_block_start"
            and e["content_block"]["type"] == "text"
        }
        if self.stop == "tool_use":
            yield from (e for e in events if not self.chat or e["index"] not in texts)
            return
        if self.chat or len(texts) <= 1:
            yield from events
            return
        # Keep hosted actions and their results in order. Collapse only text
        # block boundaries, retaining the actual streamed JSON fragments.
        index = next(iter(texts))
        parts = {i: [b.get("text", "")] for i, b in texts.items()}
        cites = {i: list(b.get("citations") or []) for i, b in texts.items()}
        for event in events:
            i = event["index"]
            if i not in texts:
                yield event
            elif event["type"] == "content_block_delta":
                delta = event["delta"]
                if delta["type"] == "text_delta":
                    parts[i].append(delta["text"])
                elif delta["type"] == "citations_delta":
                    cites[i].append(delta["citation"])
        yield {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "text", "text": ""},
        }
        start = 0
        self.joined_refs = []
        for i, chunks in parts.items():
            end = start
            for chunk in chunks:
                if chunk:
                    end += len(chunk)
                    yield {
                        "type": "content_block_delta",
                        "index": index,
                        "delta": {"type": "text_delta", "text": chunk},
                    }
            self.joined_refs.extend(annotations(cites[i], start, end))
            start = end
        yield {"type": "content_block_stop", "index": index}

    def _flush(self, staged, stop):
        # Keep peak memory bounded by the input events and one outgoing
        # frame. Long structured answers can contain many small fragments.
        for event in self._project_events(staged):
            yield from self._translate(event)
        yield from self._translate(stop)

    def events(self, event):
        kind = event["type"]
        if self.staged is not None:
            if kind in (
                "content_block_start",
                "content_block_delta",
                "content_block_stop",
            ):
                self.staged.append(event)
                return []
            if kind == "message_stop":
                staged, self.staged = self.staged, None
                return self._flush(staged, event)
            if kind == "error":
                self.staged = None
        return self._translate(event)

    def _translate(self, event):
        kind, i = event["type"], event.get("index")
        if kind == "content_block_start" and event["content_block"]["type"] == "text":
            self.citations[i] = list(event["content_block"].get("citations") or [])
        if (
            kind == "content_block_delta"
            and event["delta"]["type"] == "citations_delta"
            and i in self.citations
        ):
            self.citations[i].append(event["delta"].get("citation"))
            return []
        if kind == "message_start":
            self.usage = dict(event["message"].get("usage") or {})
        elif kind == "message_delta":
            self.usage.update(event.get("usage") or {})
            self.stop = event["delta"].get("stop_reason") or self.stop
            return []
        elif kind == "error":
            error = event.get("error", {})
            if self.chat:
                return [(None, {"error": error}), (None, "[DONE]")]
            return [
                self._emit(
                    "error",
                    code=error.get("type", "server_error"),
                    message=error.get("message", "Streaming failure"),
                    param=None,
                )
            ]
        return self._chat_events(event) if self.chat else self._response_events(event)

    def _chunk(self, delta, reason=None):
        chunk = {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]
            if delta is not None
            else [],
        }
        if delta is None:
            chunk["usage"] = _usage(self.usage, True)
        return None, chunk

    def _chat_events(self, event):
        kind, i = event["type"], event.get("index")
        text_key = (
            "refusal" if self.structured and self.stop == "refusal" else "content"
        )
        if kind == "message_start":
            delta = {"role": "assistant"}
            if not self.structured:
                delta["content"] = ""
            return [self._chunk(delta)]
        if kind == "content_block_start":
            b = event["content_block"]
            if b["type"] == "tool_use":
                j = self.tool_indices[i] = len(self.tool_indices)
                if not b.get("input"):
                    self.empty_arguments.add(i)
                call = _chat_call(b, _encode(b["input"]) if b.get("input") else "")
                if self.legacy_call_id:
                    if j:
                        raise ValueError("Expected one legacy function call")
                    return [self._chunk({"function_call": self._legacy_function(call)})]
                if not b.get("input"):
                    # Name first, argument fragments next, as on the public wire.
                    call["function"].pop("arguments")
                return [self._chunk({"tool_calls": [dict(index=j, **call)]})]
            if b["type"] == "text":
                self.text_start = self.text_length
                if b.get("text"):
                    self.text_length += len(b["text"])
                    return [self._chunk({text_key: b["text"]})]
        if kind == "content_block_delta":
            delta = event["delta"]
            if delta["type"] == "text_delta" and i in self.citations:
                self.text_length += len(delta["text"])
                return [self._chunk({text_key: delta["text"]})]
            if delta["type"] == "input_json_delta" and i in self.tool_indices:
                if delta["partial_json"]:
                    self.empty_arguments.discard(i)
                if self.legacy_call_id:
                    return [
                        self._chunk(
                            {"function_call": {"arguments": delta["partial_json"]}}
                        )
                    ]
                part = {
                    "index": self.tool_indices[i],
                    "function": {"arguments": delta["partial_json"]},
                }
                return [self._chunk({"tool_calls": [part]})]
        if kind == "content_block_stop" and i in self.citations:
            refs = annotations(
                self.citations.pop(i), self.text_start, self.text_length, chat=True
            )
            if refs:
                return [self._chunk({"annotations": refs})]
        if kind == "content_block_stop" and i in self.empty_arguments:
            self.empty_arguments.remove(i)
            if self.legacy_call_id:
                return [self._chunk({"function_call": {"arguments": "{}"}})]
            part = {"index": self.tool_indices[i], "function": {"arguments": "{}"}}
            return [self._chunk({"tool_calls": [part]})]
        if kind == "message_stop":
            data = (
                {"refusal": "Request declined by the model."}
                if self.stop == "refusal" and not self.text_length
                else {}
            )
            items = [
                self._chunk(data, _finish(self.stop, legacy=bool(self.legacy_call_id)))
            ]
            # vm2api's Chat encoder always sends exactly one usage-only
            # chunk after a normal finish, even without stream_options.
            items.append(self._chunk(None))
            return [*items, (None, "[DONE]")]
        return []

    def _emit(self, kind, **data):
        item = dict(type=kind, sequence_number=self.sequence, **data)
        self.sequence += 1
        return kind, item

    def _response_events(self, event):
        kind, i = event["type"], event.get("index")
        if kind == "message_start":
            start = self._envelope([], False)
            return [
                self._emit("response.created", response=start),
                self._emit("response.in_progress", response=start),
            ]
        if kind == "message_stop":
            pending = self.web.finish(self._emit)
            end = self._envelope(self.outputs, True)
            return [*pending, self._emit("response." + end["status"], response=end)]
        events = []
        if kind == "content_block_start":
            b = event["content_block"]
            if b["type"] not in ("text", "tool_use"):
                return self.web.events(event, self._emit)
            j = self.indices[i] = len(self.outputs)
            item = self._item(b, False)
            self.outputs.append(item)
            events.append(
                self._emit(
                    "response.output_item.added",
                    output_index=j,
                    item={**item, "content": []}
                    if item["type"] == "message"
                    else item.copy(),
                )
            )
            if item["type"] == "message":
                part = {
                    "type": "output_text",
                    "text": "",
                    "annotations": [],
                }
                item["content"].append(part)
                events.append(
                    self._emit(
                        "response.content_part.added",
                        item_id=item["id"],
                        output_index=j,
                        content_index=0,
                        part=part.copy(),
                    )
                )
                initial = b.get("text", "")
            else:
                initial = _encode(b["input"]) if b.get("input") else ""
            if initial:
                events.append(self._delta(item, j, initial))
            return events
        if i not in self.indices:
            return self.web.events(event, self._emit)
        j = self.indices[i]
        item = self.outputs[j]
        if kind == "content_block_delta":
            d = event["delta"]
            if d["type"] in ("text_delta", "input_json_delta"):
                return [self._delta(item, j, d.get("text", d.get("partial_json", "")))]
        if kind == "content_block_stop":
            pos = {"item_id": item["id"], "output_index": j}
            if item["type"] == "message":
                part = item["content"][0]
                part["text"] = "".join(self.fragments.pop(j, []))
                refs = annotations(self.citations.pop(i, []), 0, len(part["text"]))
                if self.joined_refs is not None:
                    refs = self.joined_refs
                part["annotations"] = refs
                for index, ref in enumerate(refs):
                    events.append(
                        self._emit(
                            "response.output_text.annotation.added",
                            **pos,
                            content_index=0,
                            annotation_index=index,
                            annotation=ref,
                        )
                    )
                events.append(
                    self._emit(
                        "response.output_text.done",
                        **pos,
                        content_index=0,
                        text=part["text"],
                    )
                )
                events.append(
                    self._emit(
                        "response.content_part.done", **pos, content_index=0, part=part
                    )
                )
            else:
                if j not in self.fragments:
                    events.append(self._delta(item, j, "{}"))
                item["arguments"] = "".join(self.fragments.pop(j))
                events.append(
                    self._emit(
                        "response.function_call_arguments.done",
                        **pos,
                        arguments=item["arguments"],
                    )
                )
            item["status"] = (
                "incomplete"
                if self.structured
                and item["type"] == "message"
                and self.stop in ("max_tokens", "refusal")
                else "completed"
            )
            events.append(
                self._emit("response.output_item.done", output_index=j, item=item)
            )
        return events

    def _delta(self, item, j, chunk):
        pos = {"item_id": item["id"], "output_index": j, "delta": chunk}
        if chunk:
            self.fragments.setdefault(j, []).append(chunk)
        if item["type"] == "message":
            return self._emit("response.output_text.delta", **pos, content_index=0)
        return self._emit("response.function_call_arguments.delta", **pos)
