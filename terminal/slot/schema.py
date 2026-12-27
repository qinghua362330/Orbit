"""Validate requests before reserving a CLI session or writing a turn."""

import hashlib
import json
import re

import media
from turn_options import (
    OPTIONS,
    cache_layout,
    cache_policy,
    check,
    configure,
    native_cache_layout,
    output,
)

MODELS = ("sonnet", "opus", "haiku")
MODEL_PATTERN = re.compile(
    r"(?:haiku|(?:opus|sonnet|claude-[\w.-]{1,96})(?:\[1m\])?)", re.ASCII
)
DEEPSEEK_MODEL = "deepseek-flash"
INFERENCE_PATHS = ("/v1/messages", "/v1/chat/completions", "/v1/responses")
# The CLI reads a private file, so argv limits do not apply. Bound the
# complete prompt separately from attachments and the overall HTTP body.
MAX_SYSTEM_BYTES = 4 * 1024 * 1024


def text(blocks):
    if isinstance(blocks, str):
        return blocks
    check(
        isinstance(blocks, list)
        and all(
            isinstance(b, dict)
            and b.get("type") == "text"
            and isinstance(b.get("text"), str)
            for b in blocks
        ),
        "Expected text blocks",
    )
    return "".join(b["text"] for b in blocks)


ASSISTANT_DATA = frozenset(
    {
        "server_tool_use",
        "web_search_tool_result",
        "web_fetch_tool_result",
        "code_execution_tool_result",
        "bash_code_execution_tool_result",
        "text_editor_code_execution_tool_result",
        "tool_search_tool_result",
        "container_upload",
        "thinking",
        "redacted_thinking",
        "compaction",
    }
)


def _tool_content(value):
    if isinstance(value, str):
        return value
    check(
        isinstance(value, list) and all(isinstance(v, dict) for v in value),
        "Invalid tool result content",
    )
    if not value or all(v.get("type") == "text" for v in value):
        return text(value)
    result = []
    for v in value:
        if v.get("type") == "image":
            result.append(media.normalize_block(v))
        else:
            result.append({"type": "text", "text": text([v])})
    return result


def normalize(m):
    check(
        isinstance(m, dict) and m.get("role") in ("assistant", "user"),
        "Invalid message role",
    )
    parts = m.get("content")
    if isinstance(parts, str):
        parts = [{"type": "text", "text": parts}]
    check(isinstance(parts, list) and parts, "Empty content")
    blocks = []
    for b in parts:
        check(isinstance(b, dict), "Invalid content block")
        t = b.get("type")
        if t == "text":
            s = text([b])
            item = {"type": "text", "text": s}
            if b.get("cache_control") is not None and m["role"] == "user":
                item["cache_control"] = cache_policy(b["cache_control"])
            if not s:
                continue
            if (
                blocks
                and blocks[-1]["type"] == "text"
                and "cache_control" not in blocks[-1]
                and "cache_control" not in item
            ):
                blocks[-1]["text"] += s
            else:
                blocks.append(item)
        elif t in ("image", "document") and m["role"] == "user":
            blocks.append(media.normalize_block(b))
        elif isinstance(t, str) and t in ASSISTANT_DATA and m["role"] == "assistant":
            # Only used to check an existing transcript. Never submit assistant
            # blocks as live tool calls or recreate a missing signed block.
            blocks.append({k: v for k, v in b.items() if k != "cache_control"})
        elif t == "tool_use" and m["role"] == "assistant":
            check(
                isinstance(b.get("id"), str)
                and isinstance(b.get("name"), str)
                and isinstance(b.get("input"), dict),
                "Invalid tool_use",
            )
            blocks.append(
                {"type": t, "id": b["id"], "name": b["name"], "input": b["input"]}
            )
        elif t == "tool_result" and m["role"] == "user":
            check(
                isinstance(b.get("tool_use_id"), str)
                and isinstance(b.get("is_error", False), bool),
                "Invalid tool_result",
            )
            blocks.append(
                {
                    "type": t,
                    "tool_use_id": b["tool_use_id"],
                    "content": _tool_content(b.get("content", "")),
                    "is_error": b.get("is_error", False),
                }
            )
        else:
            raise ValueError("Unsupported block type or role")
    check(blocks, "Missing content")
    return {"role": m["role"], "content": blocks}


def json_chunks(data, *, canonical=False):
    # A single emoji in a caption can force a contiguous JSON string to
    # store *every* character of a multi-megabyte attachment as four bytes.
    # Keep strings separate and bound the temporary UTF-8 buffer.
    encoder = json.JSONEncoder(
        sort_keys=canonical, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    for part in encoder.iterencode(data):
        if len(part) <= 65536:
            yield part.encode()
        else:
            for start in range(0, len(part), 65536):
                yield part[start : start + 65536].encode()


def digest(data):
    # Keep canonical bytes identical to the original v1 archive format.
    state = hashlib.sha256()
    for chunk in json_chunks(data, canonical=True):
        state.update(chunk)
    return state.hexdigest()


def session_profile(model, system="", tools=None, effort=None):
    return digest([model, system, tools or {}, effort])


def _system_prompt(parts):
    # Check the aggregate (including separators) before joining. A large
    # string containing a single non-BMP character can otherwise expand 4x.
    remaining = MAX_SYSTEM_BYTES
    error = f"Combined system prompt exceeds {MAX_SYSTEM_BYTES} UTF-8 bytes"
    for part in parts:
        check("\x00" not in part, "System prompt must not contain NUL (U+0000)")
        check(len(part) <= remaining, error)
        try:
            remaining -= len(part.encode())
        except UnicodeEncodeError:
            raise ValueError("System prompt must be valid UTF-8") from None
        check(remaining >= 0, error)
        remaining -= 2  # Next part, if present, is preceded by two newlines.
    return "\n\n".join(parts)


def profile_prompt(system, original):
    # Older official clients include a changing transport annotation as the
    # first standalone system block on every HTTP turn. It is not an instruction.
    # Exclude that block only from local history equality. Do not edit the actual
    # system prompt, identity, client settings, headers, or provider request.
    if isinstance(original, list) and len(original) >= 2:
        first = original[0].get("text", "")
        if (
            first.startswith("x-anthropic-billing-header:")
            and len(first) <= 512
            and first.isascii()
            and first.isprintable()
            and original[1].get("text", "").strip()
        ):
            return system[len(first) :]
    return system


def plain_conversation(route, model, profile):
    # The panel can replay the exact model, token budget and route. It has
    # neither the original system prompt nor the tools or effort setting.
    return route in INFERENCE_PATHS and profile == session_profile(model)


class Request:
    def __init__(
        self,
        b,
        *,
        deepseek=False,
        prepare=False,
        declared_tools=None,
        native_cache=False,
    ):
        self.affinity = None
        check(isinstance(b, dict), "Expected JSON object")
        unknown = (
            set(b) - OPTIONS - {"model", "messages", "max_tokens", "system", "stream"}
        )
        check(not unknown, "Unsupported fields: " + ", ".join(sorted(unknown))[:140])
        self.short_cache = False
        if native_cache:
            b, self.short_cache = native_cache_layout(b)
            if declared_tools is not None:
                catalog, short = native_cache_layout({"tools": declared_tools})
                declared_tools = catalog["tools"]
                self.short_cache |= short
        else:
            b = cache_layout(b)
        self.effort, fmt = output(b)
        self.model = b.get("model")
        check(
            isinstance(self.model, str)
            and (
                MODEL_PATTERN.fullmatch(self.model)
                or (deepseek and self.model == DEEPSEEK_MODEL)
            ),
            "Use deepseek-flash or a Claude alias"
            if deepseek
            else "Expected a Claude model or alias",
        )
        if deepseek:
            self.model = DEEPSEEK_MODEL
        self.tokens = b.get("max_tokens", 4096)
        check(
            type(self.tokens) is int and 1 <= self.tokens <= 1000000,
            "Positive max_tokens required",
        )
        self.stream = b.get("stream", False)
        check(isinstance(self.stream, bool), "stream must be boolean")
        system = text(b.get("system", ""))
        system_parts = [system] if system else []
        # The official client can attach a scoped system block after its first
        # user message. On later turns the same block becomes a plain string.
        # A CLI worker can have one stable system prompt. Preserve that text
        # when launching it and include it in the profile before session lookup.
        messages = []
        if not prepare:
            check(
                isinstance(b.get("messages"), list) and b["messages"],
                "Expected nonempty messages",
            )
            for m in b["messages"]:
                if (
                    isinstance(m, dict)
                    and m.get("role") == "system"
                    and "output_config" in m
                ):
                    scoped = m["output_config"]
                    check(
                        isinstance(scoped, dict) and set(scoped) <= {"effort"},
                        "Unsupported system marker",
                    )
                    effort = scoped.get("effort")
                    check(
                        effort in (None, "low", "medium", "high", "xhigh", "max")
                        and (not self.effort or not effort or effort == self.effort),
                        "Changing effort requires a new session",
                    )
                    self.effort = self.effort or effort
                    extra = text(m.get("content"))
                    if extra:
                        system_parts.append(extra)
                else:
                    messages.append(normalize(m))
        self.system = _system_prompt(system_parts)
        configure(self, b, fmt, deepseek, declared_tools)
        stable_prompt = profile_prompt(self.system, b.get("system"))
        self.profile = session_profile(
            self.model, stable_prompt, self.tools, self.effort
        )
        if self.definitions is not None or self.scope or b.get("inference_geo"):
            self.profile = digest(
                [self.profile, self.definitions, self.scope, b.get("inference_geo")]
            )

        if prepare:
            self.messages = []
            self.results = {}
            self.prompt = None
            return
        media.validate_batch(messages)
        if deepseek:
            for m in messages:
                for v in m["content"]:
                    check(
                        v["type"] not in ("image", "document")
                        and not (
                            v["type"] == "tool_result"
                            and isinstance(v["content"], list)
                        ),
                        "This DeepSeek slot accepts text only",
                    )
        self.messages = messages
        check(self.messages, "Missing messages")
        check(self.messages[-1]["role"] == "user", "Last message must be user")
        last = self.messages[-1]["content"]
        self.results = {}
        if any(k["type"] == "tool_result" for k in last):
            followup = []
            for k in last:
                if k["type"] != "tool_result":
                    # The official CLI can silently omit a document queued
                    # during a tool call. Never acknowledge a missing input.
                    check(
                        k["type"] in ("text", "image"),
                        "Send documents in a separate user turn after tool results",
                    )
                    followup.append(k)
                    continue
                check(
                    not followup and k["tool_use_id"] not in self.results,
                    "Supply one result per tool before any additional user content",
                )
                self.results[k["tool_use_id"]] = {
                    "content": media.mcp_content(k["content"], normalized=True),
                    "isError": k["is_error"],
                }
            self.prompt = followup or None
        else:
            if all(v["type"] == "text" and len(v) == 2 for v in last):
                self.prompt = text(last)
                check(self.prompt.strip(), "Empty prompt")
            else:
                check(
                    any(v["type"] != "text" or v["text"].strip() for v in last),
                    "Empty prompt",
                )
                self.prompt = last
