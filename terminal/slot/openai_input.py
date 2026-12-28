"""Normalize one OpenAI-compatible request without reading any external source."""

import hashlib
import json
import math
import re
from itertools import chain

from contracts import MAX_TOOL_DEFINITIONS
from media import openai_block
from openai_web import web_name, web_tool

_TEXT = ("text", "input_text", "output_text")
_TOOL_TEXT = (*_TEXT, "")
_MEDIA = ("image_url", "input_image", "file", "input_file")
_NAME = re.compile(r"[\w-]{1,64}", re.ASCII)


def _sequence(value, field):
    if not isinstance(value, list) or any(not isinstance(v, dict) for v in value):
        raise ValueError(f"{field} must be an array of objects")
    return value


def _text(value):
    if isinstance(value, str):
        return value
    parts = []
    for block in _sequence(value, "content"):
        if block.get("type") not in _TEXT or not isinstance(block.get("text"), str):
            raise ValueError("Expected text content")
        parts.append(block["text"])
    return "".join(parts)


def _reject_search_event(kind):
    if kind == "tool_reference":
        raise ValueError("tool_reference requires an Anthropic ToolSearch result")
    if kind in ("tool_search_call", "tool_search_output"):
        raise ValueError(
            "Cannot replay tool_search_call or tool_search_output as a function. "
            "Use function_call and function_call_output for client tools"
        )


def _content(value, *, media):
    """Keep media interleaved with text. Never concatenate across a file."""
    if isinstance(value, str):
        return [{"type": "text", "text": value}] if value else []
    if isinstance(value, dict):
        _reject_search_event(value.get("type"))
    parts = []
    for block in _sequence(value, "content"):
        kind = block.get("type")
        _reject_search_event(kind)
        if media and kind in _MEDIA:
            parts.append(openai_block(block))
        elif kind in _TEXT:
            text = _text([block])
            if text:
                item = {"type": "text", "text": text}
                if block.get("cache_control") is not None:
                    item["cache_control"] = block["cache_control"]
                parts.append(item)
        else:
            raise ValueError("Only user inputs and tool results accept inline media")
    return parts


def _tool_result_content(value):
    if isinstance(value, str):
        return value
    # Both OpenAI wire parsers join text-only results with newlines. Read
    # the original array before _content drops empty blocks, including at
    # either end. The resulting string is used for both delivery and history.
    if isinstance(value, list):
        lines = []
        for block in value:
            if isinstance(block, str):
                lines.append(block)
            elif isinstance(block, dict) and block.get("type", "") in _TOOL_TEXT:
                if not isinstance(block.get("text"), str):
                    raise ValueError("Expected text content")
                if block.get("cache_control") is not None:
                    raise ValueError("Tool results do not support cache_control")
                lines.append(block["text"])
            else:
                break
        else:
            return "\n".join(lines)

    # Mixed results keep the original text/image order and media checks.
    parts = _content(value, media=True)
    if any(p["type"] not in ("text", "image") or "cache_control" in p for p in parts):
        raise ValueError(
            "Tool results support only text and inline images without cache_control"
        )
    return parts


def _tool_result(item, chat):
    value = item.get("content" if chat else "output")
    result = {
        "type": "tool_result",
        "tool_use_id": item.get("tool_call_id" if chat else "call_id"),
        "content": _tool_result_content(value),
    }
    if "is_error" in item:
        result["is_error"] = item["is_error"]
    return result


def _function(item, chat):
    if item.get("type") != "function":
        raise ValueError("Only function tools are supported")
    fn = item.get("function") if chat else item
    if (
        not isinstance(fn, dict)
        or not isinstance(fn.get("name"), str)
        or not _NAME.fullmatch(fn["name"])
    ):
        raise ValueError("Missing function name")
    return fn


def _finite(value):
    # Function arguments are themselves encoded JSON. Apply the same checks
    # here that the HTTP decoder applies to the enclosing request.
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


def _call(item, chat):
    fn = _function(item, True) if chat else item
    if not isinstance(fn.get("name"), str) or not _NAME.fullmatch(fn["name"]):
        raise ValueError("Invalid function name")
    call_id = item.get("id" if chat else "call_id")
    if not isinstance(call_id, str) or not call_id:
        raise ValueError("Expected a nonempty function call ID")
    arguments = fn.get("arguments")
    if not isinstance(arguments, str) or not arguments:
        raise ValueError("Expected JSON string for function arguments")
    try:
        args = json.loads(arguments, parse_constant=_finite, parse_float=_finite)
    except (ValueError, RecursionError):
        raise ValueError("Malformed JSON in function arguments") from None
    if not isinstance(args, dict):
        raise TypeError("Expected JSON object for function arguments")
    return {
        "type": "tool_use",
        "id": call_id,
        "name": fn.get("name"),
        "input": args,
    }


def _response_items(items):
    """Separate explicit declarations from conversation and tool output."""
    messages, additions = [], []
    for item in items:
        if item.get("type") != "additional_tools":
            messages.append(item)
            continue
        _check_keys(item, {"type", "tool", "tools"}, "additional_tools.")
        if ("tool" in item) == ("tools" in item):
            raise ValueError("additional_tools requires exactly one of tool or tools")
        entries = [item["tool"]] if "tool" in item else item["tools"]
        if not _sequence(entries, "additional_tools"):
            raise ValueError("Empty additional_tools declaration")
        additions.extend(entries)
    return messages, additions


def _messages(body, chat):
    key = "messages" if chat or body.get("input") is None else "input"
    if key == "input" and body.get("messages") is not None:
        raise ValueError("Use input or messages, not both")
    items = body.get(key)
    if key == "input" and isinstance(items, str):
        items = [{"role": "user", "content": items}]
    items = _sequence(items, key)
    if chat and any(m.get("function_call") is not None for m in items):
        # A modern Chat client can echo older, completed function exchanges.
        # Its active handoff and declarations must remain modern.
        names = {
            _function(tool, True)["name"]
            for tool in _sequence(body.get("tools"), "tools")
            if tool.get("type") == "function"
        }
        items = list(_legacy_messages(items, names, completed_only=True))
    additions = []
    if key == "input":
        items, additions = _response_items(items)
    system, messages = [], []
    if not chat and body.get("instructions") is not None:
        system.append(_text(body["instructions"]))
    needs_assistant = False

    def group(role, *, separate=False, results=False):
        # Consecutive tool replies form one batch, even though Messages
        # represents both that batch and ordinary input with the user role.
        if (
            separate
            or not messages
            or messages[-1]["role"] != role
            or (
                role == "user"
                and (messages[-1]["content"][0]["type"] == "tool_result") != results
            )
        ):
            messages.append({"role": role, "content": []})
        return messages[-1]["content"]

    for index, item in enumerate(items):
        role = item.get("role")
        kind = item.get("type", "message")
        _reject_search_event(kind)
        if kind == "additional_tools":
            raise ValueError("additional_tools requires Responses input")
        if needs_assistant and kind != "web_search_call":
            if kind != "function_call" and (kind != "message" or role != "assistant"):
                raise ValueError("Web-only history requires previous_response_id")
            needs_assistant = False
        if role == "function" or item.get("function_call") is not None:
            raise ValueError("Use tool_calls and tool_call_id for function history")
        if kind == "function_call":
            group("assistant").append(_call(item, False))
        elif kind == "function_call_output" or role == "tool":
            result = _tool_result(item, kind != "function_call_output")
            group("user", results=True).append(result)
        elif not chat and kind == "web_search_call":
            # This is a read-only record in an echoed Responses history. The
            # same CLI session owns the actual search and encrypted results.
            if (
                not messages
                or index == len(items) - 1
                or not isinstance(item.get("id"), str)
                or not re.fullmatch("ws_[a-f0-9]{32}", item["id"])
                or item.get("status") not in ("completed", "failed", "incomplete")
            ):
                raise ValueError("Only past web_search_call items can be echoed")
            # A display record must not collapse two user turns together.
            needs_assistant = messages[-1]["role"] != "assistant"
        elif key == "input" and kind in ("input_text", "input_image", "input_file"):
            for block in _content([item], media=True):
                group("user").append(block)
        elif kind != "message":
            raise ValueError("Unsupported input item type")
        elif role in ("system", "developer"):
            content = _text(item.get("content"))
            if not messages:
                system.append(content)
                continue
            if not content.strip() or item.get("tool_calls") is not None:
                raise ValueError("Expected nonempty system or developer text")
            # Late context belongs to this turn, not the session's launch profile.
            messages.append({"role": "system", "content": content, "output_config": {}})
        elif role in ("assistant", "user"):
            calls = item.get("tool_calls")
            if calls is not None and role != "assistant":
                raise ValueError("Only assistant messages accept tool_calls")
            calls = _sequence(calls if calls is not None else [], "tool_calls")
            content = item.get("content")
            if (
                role == "assistant"
                and content is None
                and isinstance(item.get("refusal"), str)
            ):
                content = item["refusal"]
            parts = (
                _content(content, media=role == "user") if content is not None else []
            )
            if not parts and not calls:
                # Responses can emit an empty output_text beside a function
                # call. Keep the turn boundary until we know it has a visible
                # sibling. Never collapse two user turns around an empty echo.
                empty_echo = (
                    not chat
                    and role == "assistant"
                    and isinstance(content, list)
                    and content
                    and all(b["type"] == "output_text" for b in content)
                )
                if not empty_echo:
                    raise ValueError("Missing message content")
            # The Messages validator must see independent user turns to apply
            # its explicit-session guard. Tool replies and flat input blocks
            # still form one turn, regardless of how many calls were returned.
            blocks = group(role, separate=role == "user")
            blocks.extend(parts)
            for call in calls:
                blocks.append(_call(call, True))
        else:
            raise ValueError("Unsupported message role")
    if any(m["role"] == "assistant" and not m["content"] for m in messages):
        raise ValueError("Missing message content")
    return messages, "\n\n".join(system), additions


def _reasoning_effort(body):
    # The existing Messages request profile controls CLI reuse and --effort.
    # Never pick one spelling over a conflicting value or infer a backend.
    fields = {
        "reasoning_effort": body.get("reasoning_effort"),
        "effort": body.get("effort"),
    }
    for name in ("reasoning", "output_config"):
        config = body.get(name)
        if config is not None:
            if not isinstance(config, dict):
                raise ValueError(f"{name} must be an object")
            fields[name + ".effort"] = config.get("effort")
    effort = None
    for field, value in fields.items():
        if value is None:
            continue
        if (
            field in ("reasoning_effort", "reasoning.effort")
            and isinstance(value, str)
            and value.strip().lower() in ("none", "off", "disabled", "0")
        ):
            # Both vm2api OpenAI parsers treat these as a switch. "none"
            # is never a valid --effort argument for the installed CLI.
            value = "none"
        elif value not in ("low", "medium", "high", "xhigh", "max"):
            raise ValueError(f"{field} must be low, medium, high, xhigh or max")
        if effort is not None and effort != value:
            raise ValueError("Conflicting reasoning effort settings")
        effort = value
    return effort


# Transport and storage hints never identify a session, change the upstream,
# or become part of a prompt. Generation settings must be mapped or refused.
_COMMON = {
    "model",
    "messages",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "stream",
    "stream_options",
    "max_tokens",
    "max_output_tokens",
    "max_completion_tokens",
    "top_p",
    "top_k",
    "temperature",
    "stop",
    "stop_sequences",
    "reasoning",
    "reasoning_effort",
    "effort",
    "output_config",
    "thinking",
    "response_format",
    "output_format",
    "text",
    "metadata",
    "cache_control",
    "service_tier",
    "inference_geo",
    "speed",
    "context_management",
    "diagnostics",
    "store",
    "background",
    "user",
    "safety_identifier",
    "prompt_cache_key",
    "client_metadata",
    "n",
    "modalities",
    "frequency_penalty",
    "presence_penalty",
    "logit_bias",
    "logprobs",
    "top_logprobs",
    "verbosity",
}
_RESPONSES = {"input", "instructions", "include", "truncation"}
_PASSTHROUGH = (
    "temperature",
    "top_p",
    "top_k",
    "thinking",
    "cache_control",
    "service_tier",
    "inference_geo",
    "speed",
    "context_management",
    "diagnostics",
)


def _check_keys(options, allowed, prefix=""):
    for key in options:
        if key not in allowed and options[key] is not None:
            label = key if re.fullmatch("[a-z][a-z_]{0,47}", key) else "(unknown)"
            raise ValueError(f"Unsupported option: {prefix}{label}")


def _dict(value, name):
    if value is not None and not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value or {}


def _check_options(body, chat):
    if (
        body.get("previous_response_id") is not None
        or body.get("conversation") is not None
    ):
        raise ValueError("Use only the new input when resuming a response")
    if body.get("functions") is not None or body.get("function_call") is not None:
        raise ValueError(
            "Use tools and tool_choice instead of functions and function_call"
        )
    _check_keys(body, _COMMON | ({"web_search_options"} if chat else _RESPONSES))
    if body.get("n") is not None and (type(body["n"]) is not int or body["n"] != 1):
        raise ValueError("Only n=1 is supported")
    for name in ("store", "background", "logprobs"):
        if body.get(name) is not None and body[name] is not False:
            raise ValueError(f"Only {name}=false is supported")
    for name in ("frequency_penalty", "presence_penalty", "top_logprobs"):
        if body.get(name) not in (None, 0):
            raise ValueError(f"Nonzero {name} is not supported")
    if body.get("logit_bias") not in (None, {}):
        raise ValueError("Nonempty logit_bias is not supported")
    if body.get("modalities") not in (None, ["text"]):
        raise ValueError("Only text output modalities are supported")
    if body.get("service_tier") not in (None, "auto", "standard_only"):
        raise ValueError("Expected service_tier=auto or standard_only")
    if body.get("speed") not in (None, "standard", "fast"):
        raise ValueError("Expected speed=standard or fast")
    if body.get("truncation") not in (None, "disabled"):
        raise ValueError("Only truncation=disabled is supported")
    # Codex can ask for an optional encrypted field on reasoning items. This
    # adapter emits no such items and never invents encrypted content.
    include = body.get("include")
    if include is not None and (
        not isinstance(include, list)
        or any(
            v
            not in (
                "reasoning.encrypted_content",
                "web_search_call.results",
                "web_search_call.action.sources",
            )
            for v in include
        )
    ):
        raise ValueError("Unsupported Responses include selection")
    _dict(body.get("metadata"), "metadata")
    opts = _dict(body.get("stream_options"), "stream_options")
    _check_keys(opts, {"include_usage", "include_obfuscation"}, "stream_options.")
    if opts.get("include_usage") is not None and not isinstance(
        opts["include_usage"], bool
    ):
        raise ValueError("stream_options.include_usage must be a boolean")
    if (
        opts.get("include_obfuscation") is not None
        and opts["include_obfuscation"] is not False
    ):
        raise ValueError("stream_options.include_obfuscation is not supported")
    reasoning = _dict(body.get("reasoning"), "reasoning")
    _check_keys(reasoning, {"effort", "summary"}, "reasoning.")
    if reasoning.get("summary") not in (None, "auto"):
        raise ValueError("Explicit reasoning.summary is not supported")
    if body.get("verbosity") not in (None, "medium"):
        raise ValueError("Unsupported verbosity")


def normalize_schema(node, depth=0):
    """Copy schema nodes, closing objects with properties as in vm2api."""
    # Match vm2api cc_native. Restrict objects with named fields, not a bare
    # object from json_object (closing that schema would allow only {}).
    if not isinstance(node, dict):
        return node
    if depth > 32:
        raise ValueError("JSON schema is too deeply nested")
    result = node.copy()
    if node.get("type") == "object" and isinstance(node.get("properties"), dict):
        result.setdefault("additionalProperties", False)
    for k in ("properties", "$defs", "definitions"):
        if isinstance(node.get(k), dict):
            result[k] = {
                name: normalize_schema(v, depth + 1) for name, v in node[k].items()
            }
    if "items" in node:
        result["items"] = normalize_schema(node["items"], depth + 1)
    for k in ("anyOf", "oneOf", "allOf"):
        if isinstance(node.get(k), list):
            result[k] = [normalize_schema(v, depth + 1) for v in node[k]]
    return result


def normalize_format(fmt):
    """Translate either API's format to Messages output_config.format."""
    fmt = _dict(fmt, "response format")
    kind = fmt.get("type")
    if kind in ("text", "json_object"):
        _check_keys(fmt, {"type"}, "response_format.")
        if kind == "text":
            return None
        return {"type": "json_schema", "schema": {"type": "object"}}
    if kind != "json_schema":
        raise ValueError("Expected text, json_object or json_schema format")
    spec = fmt
    if "json_schema" in fmt:
        _check_keys(fmt, {"type", "json_schema"}, "response_format.")
        spec = _dict(fmt["json_schema"], "json_schema")
        # vm2api also accepts the schema itself as json_schema. Preserve the
        # normal nested OpenAI wrapper and reject empty or name-only objects.
        if "schema" not in spec and any(
            key in spec
            for key in ("type", "properties", "$ref", "anyOf", "oneOf", "allOf")
        ):
            spec = {"schema": spec}
    _check_keys(
        spec, {"type", "schema", "name", "description", "strict"}, "json_schema."
    )
    if spec.get("strict") is not None and not isinstance(spec["strict"], bool):
        raise ValueError("json_schema.strict must be a boolean")
    for key in ("name", "description"):
        if spec.get(key) is not None and not isinstance(spec[key], str):
            raise ValueError(f"json_schema.{key} must be a string")
    if "schema" not in spec or not isinstance(spec["schema"], dict):
        raise ValueError("json_schema requires a schema object")
    return {"type": "json_schema", "schema": normalize_schema(spec["schema"])}


def _output_config(body):
    config = _dict(body.get("output_config"), "output_config")
    _check_keys(config, {"effort", "format", "task_budget"}, "output_config.")
    text = _dict(body.get("text"), "text")
    _check_keys(text, {"format", "verbosity"}, "text.")
    if text.get("verbosity") not in (None, "medium"):
        raise ValueError("Unsupported text.verbosity")
    formats = [
        normalize_format(f)
        for f in (
            config.get("format"),
            body.get("response_format"),
            text.get("format"),
            body.get("output_format"),
        )
        if f is not None
    ]
    if any(f != formats[0] for f in formats):
        raise ValueError("Conflicting response formats")
    converted = {}
    if formats and formats[0]:
        converted["format"] = formats[0]
    if config.get("task_budget") is not None:
        converted["task_budget"] = config["task_budget"]
    return converted


def _client_search(item, chat):
    """Only a Responses client search is representable as an ordinary function."""
    if chat:
        raise ValueError("Chat tool_search is unsupported. Declare a function tool")
    execution = item.get("execution")
    if not isinstance(execution, str) or execution.lower() != "client":
        raise ValueError("Responses tool_search requires execution='client'")
    _check_keys(
        item,
        {"type", "execution", "name", "description", "parameters", "input_schema"},
        "tool_search.",
    )
    params = item.get("parameters")
    if item.get("input_schema") is not None:
        if params is not None:
            raise ValueError("Use only one tool_search parameter schema")
        params = item["input_schema"]
    if params is None:
        params = {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        }
    return {
        "type": "function",
        "name": item.get("name", "tool_search"),
        "description": item.get("description"),
        "parameters": params,
    }


def _tools(body, chat, additions):
    raw = body.get("tools")
    entries = _sequence(raw if raw is not None else [], "tools")
    if chat and body.get("web_search_options") is not None:
        opts = _dict(body["web_search_options"], "web_search_options")
        _check_keys(
            opts, {"user_location", "search_context_size"}, "web_search_options."
        )
        entries = [*entries, {"type": "web_search", **opts}]
    if len(entries) > MAX_TOOL_DEFINITIONS:
        raise ValueError(f"Invalid tools (limit {MAX_TOOL_DEFINITIONS})")
    tools = {}
    extensions = {
        "strict",
        "cache_control",
        "input_examples",
        "allowed_callers",
        "defer_loading",
        "eager_input_streaming",
    }
    for index, item in enumerate(chain(entries, additions)):
        added = index >= len(entries)
        if item.get("type") == "tool_search":
            item = _client_search(item, chat)
        if item.get("type") != "function":
            if added:
                raise ValueError("additional_tools accepts only client functions")
            tool = web_tool(item)
            if tool["name"] in tools:
                raise ValueError("Duplicate web tool name")
            tools[tool["name"]] = tool
            continue
        fn = _function(item, chat)
        if chat:
            _check_keys(item, {"type", "function"} | extensions, "tools[].")
        _check_keys(
            fn, {"name", "description", "parameters", "type"} | extensions, "function."
        )
        name = fn["name"]
        params = fn.get("parameters")
        description = fn.get("description")
        if params is None or params == {}:
            params = {"type": "object", "properties": {}}
        tool = {
            "name": name,
            "description": description if description is not None else "",
            "input_schema": params,
        }
        for key in sorted(extensions):
            if key == "defer_loading":
                # vm2api's OpenAI parsers expose ordinary functions immediately.
                # A tool result must never grant access to another declaration.
                if any(
                    source.get(key) is not None and not isinstance(source[key], bool)
                    for source in (fn, item)
                ):
                    raise ValueError("Tool defer_loading must be a boolean")
            if (
                fn.get(key) is not None
                and item.get(key) is not None
                and fn[key] != item[key]
            ):
                raise ValueError(f"Conflicting tool {key}")
            value = fn.get(key) if fn.get(key) is not None else item.get(key)
            if value is not None and key != "defer_loading":
                tool[key] = value
        if "strict" in tool and not isinstance(tool["strict"], bool):
            raise ValueError("Tool strict must be a boolean")
        if name in tools:
            if not added or "type" in tools[name]:
                raise ValueError("Duplicate function name")
            # Compare JSON types as well as values (true is not 1). Never let
            # a repeated declaration replace the original description or flags.
            if json.dumps(tools[name]["input_schema"], sort_keys=True) != json.dumps(
                params, sort_keys=True
            ):
                raise ValueError("Conflicting additional_tools schema")
            continue
        if len(tools) >= MAX_TOOL_DEFINITIONS:
            raise ValueError(f"Invalid tools (limit {MAX_TOOL_DEFINITIONS})")
        tools[name] = tool
    return tools


def _selection(choice, tools):
    name = web_name(choice.get("type"))
    if name:
        _check_keys(choice, {"type"}, "tool_choice.")
        if name not in tools or "type" not in tools[name]:
            raise ValueError("tool_choice requires a declared web tool")
        return name
    if choice.get("type") not in ("tool", "function"):
        raise ValueError("Only declared function and web tools can be selected")
    if "function" in choice:
        _check_keys(choice, {"type", "function"}, "tool_choice.")
    else:
        _check_keys(choice, {"type", "name"}, "tool_choice.")
    target = choice.get("function", choice)
    if (
        not isinstance(target, dict)
        or not isinstance(target.get("name"), str)
        or not target["name"]
    ):
        raise ValueError("tool_choice requires a function name")
    if target is not choice:
        _check_keys(target, {"name"}, "tool_choice.function.")
    if choice["type"] == "function" and "type" in tools.get(target["name"], {}):
        raise ValueError("A function selector cannot select a hosted web tool")
    return target["name"]


def _apply_tools(request, body, chat, additions):
    tools = _tools(body, chat, additions)
    declared = None
    choice = body.get("tool_choice")
    parallel = body.get("parallel_tool_calls")
    if parallel is not None and not isinstance(parallel, bool):
        raise ValueError("parallel_tool_calls must be a boolean")
    if isinstance(choice, dict) and choice.get("type") == "allowed_tools":
        if chat:
            _check_keys(choice, {"type", "allowed_tools"}, "tool_choice.")
            choice = _dict(choice.get("allowed_tools"), "allowed_tools")
        _check_keys(choice, {"type", "mode", "tools"}, "allowed_tools.")
        mode = choice.get("mode", "auto")
        if mode not in ("auto", "required", "any"):
            raise ValueError("allowed_tools.mode must be auto or required")
        names = [
            _selection(c, tools)
            for c in _sequence(choice.get("tools"), "allowed_tools.tools")
        ]
        if not names or len(set(names)) != len(names) or not set(names) <= tools.keys():
            raise ValueError("allowed_tools must name distinct declared tools")
        if len(names) < len(tools):
            # Session identity uses the complete declared catalog. Only the
            # selected subset may be published to the model for this turn.
            declared = list(tools.values())
            tools = {key: t for key, t in tools.items() if key in names}
        choice = mode
    if isinstance(choice, dict) and choice.get("type") in (
        "none",
        "auto",
        "any",
        "required",
    ):
        _check_keys(choice, {"type"}, "tool_choice.")
        choice = choice["type"]
    if choice is not None and not isinstance(choice, (dict, str)):
        raise ValueError("Invalid tool_choice")
    if choice is None:
        kind = "auto"
    elif choice in ("auto", "none", "any", "required"):
        kind = "any" if choice == "required" else choice
    else:
        # An explicitly named function can itself be called 'auto' or 'none'.
        if isinstance(choice, dict):
            choice = _selection(choice, tools)
        if choice not in tools:
            raise ValueError("tool_choice must name a declared tool")
        kind = "tool"
    if kind == "any" and not tools:
        raise ValueError("tool_choice=required needs at least one tool")
    if tools:
        request["tools"] = list(tools.values())
    if choice is not None or (parallel is False and tools):
        spec = {"type": kind}
        if kind == "tool":
            spec["name"] = choice
        if parallel is False and kind != "none":
            spec["disable_parallel_tool_use"] = True
        request["tool_choice"] = spec
    return declared


def legacy_chat(body):
    return body.get("functions") is not None or body.get("function_call") is not None


def _legacy_messages(items, names, *, completed_only=False):
    """Translate complete, serial Chat history. Never infer a call from a result."""
    pending = None
    items = _sequence(items, "messages")
    reserved = (
        {
            f"call_fn_{i}"
            for i, m in enumerate(items)
            if m.get("function_call") is not None
        }
        if completed_only
        else set()
    )
    for index, item in enumerate(items):
        role = item.get("role")
        call = item.get("function_call")
        if completed_only and pending is None and call is None and role != "function":
            calls = item.get("tool_calls")
            modern = _sequence(calls if calls is not None else [], "tool_calls")
            if (
                item.get("type", "message") != "message"
                or item.get("tool_call_id") in reserved
                or any(c.get("id") in reserved for c in modern)
            ):
                raise ValueError("Conflicting legacy and modern call IDs")
            yield item
            continue
        if (
            item.get("type", "message") != "message"
            or item.get("tool_calls") is not None
            or item.get("tool_call_id") is not None
            or role == "tool"
        ):
            raise ValueError("Cannot mix tool and function histories")
        if role == "function":
            _check_keys(
                item,
                {"role", "type", "name", "content", "is_error"},
                "function result.",
            )
            if not pending or item.get("name") != pending[0]:
                raise ValueError("Expected the matching assistant function_call")
            if completed_only and (
                index + 1 >= len(items) or items[index + 1].get("role") != "assistant"
            ):
                raise ValueError("Modern tools require a completed function history")
            yield {**item, "role": "tool", "tool_call_id": pending[1]}
            pending = None
            continue
        if pending:
            raise ValueError("Expected a result immediately after function_call")
        if call is None:
            yield item
            continue
        if role != "assistant" or not isinstance(call, dict):
            raise ValueError("Only assistant messages accept function_call")
        if item.get("id") is not None or item.get("call_id") is not None:
            raise ValueError("Legacy function history cannot specify a call ID")
        _check_keys(call, {"name", "arguments"}, "function_call.")
        name = call.get("name")
        if not isinstance(name, str) or name not in names:
            raise ValueError("History requires a declared function")
        # vm2api's public Chat parser uses the original message index. This
        # ID is for comparing visible history only, never an execution ticket.
        pending = (name, f"call_fn_{index}")
        message = item.copy()
        message.pop("function_call")
        message["tool_calls"] = [
            {"type": "function", "id": pending[1], "function": call}
        ]
        yield message
    if pending:
        raise ValueError("Missing result for function_call")


def _legacy_chat(body):
    if any(
        body.get(k) is not None for k in ("tools", "tool_choice", "web_search_options")
    ):
        raise ValueError("Cannot mix functions and modern tool declarations")
    if (
        body.get("parallel_tool_calls") is not None
        and body["parallel_tool_calls"] is not False
    ):
        raise ValueError("Legacy function calls require a single result")
    translated = body.copy()
    definitions = translated.pop("functions", None)
    calls, names = [], set()
    for fn in _sequence(definitions if definitions is not None else [], "functions"):
        _check_keys(fn, {"name", "description", "parameters", "strict"}, "functions[].")
        if fn.get("description") is not None and not isinstance(fn["description"], str):
            raise ValueError("Function description must be text")
        if fn.get("parameters") is not None and not isinstance(fn["parameters"], dict):
            raise ValueError("Function parameters must be an object")
        function = {"type": "function", "function": fn}
        name = _function(function, True)["name"]
        if name in names or len(names) >= MAX_TOOL_DEFINITIONS:
            raise ValueError(
                f"Expected at most {MAX_TOOL_DEFINITIONS} distinct functions"
            )
        names.add(name)
        calls.append(function)
    choice = translated.pop("function_call", None)
    if isinstance(choice, dict):
        if "type" not in choice:
            _check_keys(choice, {"name"}, "function_call.")
            choice = {"type": "function", "function": choice}
        elif choice["type"] not in ("function", "auto", "none", "any", "required"):
            raise ValueError("Invalid function_call selector")
    elif isinstance(choice, str):
        choice = choice.strip()
        if choice.lower() in ("auto", "none", "any", "required"):
            choice = choice.lower()
    translated.update(
        messages=list(_legacy_messages(body.get("messages"), names)),
        tools=calls,
        tool_choice=choice,
        parallel_tool_calls=False,
    )
    return translated


def normalize_request(body, chat):
    if chat and legacy_chat(body):
        body = _legacy_chat(body)
    _check_options(body, chat)
    messages, system, additions = _messages(body, chat)
    limits = [
        body[k]
        for k in ("max_completion_tokens", "max_output_tokens", "max_tokens")
        if body.get(k) is not None
    ]
    if any(type(n) is not int or n != limits[0] for n in limits):
        raise ValueError("Use a single integer output token limit")
    request = {
        "model": body.get("model", "sonnet"),
        "max_tokens": limits[0] if limits else 4096,
        "messages": messages,
        "stream": body.get("stream") if body.get("stream") is not None else False,
    }
    if system:
        request["system"] = system
    # The Messages validator uses this only to scope local session lookup.
    metadata = body.get("metadata") or {}
    if metadata.get("user_id") is not None:
        request["metadata"] = {"user_id": metadata["user_id"]}
    for name in _PASSTHROUGH:
        if body.get(name) is not None:
            request[name] = body[name]
    for field in ("stop", "stop_sequences"):
        value = body.get(field)
        if value is None:
            continue
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or not all(
            isinstance(s, str) and s for s in value
        ):
            raise ValueError(f"{field} must be a string or list of nonempty strings")
        if request.get("stop_sequences", value) != value:
            raise ValueError("Conflicting stop sequences")
        request["stop_sequences"] = value
    output = _output_config(body)
    effort = _reasoning_effort(body)
    if effort == "none":
        if request.get("thinking") not in (None, {"type": "disabled"}):
            raise ValueError("Conflicting reasoning effort and thinking settings")
        request["thinking"] = {"type": "disabled"}
    elif effort is not None:
        output["effort"] = effort
    if output:
        request["output_config"] = output
    declared = _apply_tools(request, body, chat, additions)
    return request, declared


def expand_namespaces(body):
    # Local aliasing keeps the MCP identifier unambiguous and within 64 chars.
    tools = body.get("tools")
    flat = []
    aliases = {}
    names = {}
    for t in _sequence(tools if tools is not None else [], "tools"):
        if len(flat) >= MAX_TOOL_DEFINITIONS:
            raise ValueError(f"Invalid tools (limit {MAX_TOOL_DEFINITIONS})")
        if t.get("type") != "namespace":
            flat.append(t)
            continue
        _check_keys(t, {"type", "name", "tools", "description"}, "namespace.")
        group = t.get("name")
        if not isinstance(group, str) or not _NAME.fullmatch(group):
            raise ValueError("Invalid namespace")
        members = _sequence(t.get("tools"), "tools")
        if not members:
            raise ValueError("Empty namespace")
        if len(flat) + len(members) > MAX_TOOL_DEFINITIONS:
            raise ValueError(f"Invalid tools (limit {MAX_TOOL_DEFINITIONS})")
        for fn in members:
            name = _function(fn, False)["name"]
            alias = group + "__" + name
            if len(alias) > 64:
                alias = (
                    alias[:47] + "_" + hashlib.sha256(alias.encode()).hexdigest()[:16]
                )
            names[group, name] = alias
            aliases[alias] = (group, name)
            flat.append({**fn, "name": alias})

    def resolve(item):
        group, name = item.get("namespace"), item.get("name")
        if group is None:
            return item
        match = (
            names.get((group, name))
            if isinstance(group, str) and isinstance(name, str)
            else None
        )
        if not match:
            raise ValueError("Unknown namespaced function")
        converted = {**item, "name": match}
        del converted["namespace"]
        return converted

    b = {**body, "tools": flat}
    key = "input" if body.get("input") is not None else "messages"
    if isinstance(body.get(key), list):
        b[key] = [
            resolve(item) if item.get("type") == "function_call" else item
            for item in _sequence(body[key], key)
        ]
    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        if choice.get("type") == "allowed_tools":
            allowed = _sequence(choice.get("tools"), "allowed_tools.tools")
            b["tool_choice"] = {**choice, "tools": [resolve(c) for c in allowed]}
        else:
            b["tool_choice"] = resolve(choice)
    return b, aliases
