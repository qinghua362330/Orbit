"""Translate allow-listed generation options. Never take CLI flags or env from HTTP."""

import hashlib
import json
import math
import re
from functools import lru_cache

from openai_compat import normalize_format, normalize_schema

import contracts

PREFIX = "mcp__slot__"


def bridge_name(name):
    """Account for the MCP server prefix in the provider's 64-byte tool limit."""
    if len(PREFIX + name) <= 64 and not name.startswith("slot_long_"):
        return name
    return "slot_long_" + hashlib.sha256(name.encode("ascii")).hexdigest()[:40]


OPTIONS = {
    "cache_control",
    "container",
    "context_management",
    "diagnostics",
    "inference_geo",
    "metadata",
    "output_config",
    "response_format",
    "output_format",
    "service_tier",
    "speed",
    "stop_sequences",
    "temperature",
    "thinking",
    "tool_choice",
    "tools",
    "top_k",
    "top_p",
}
# Bound the validated control message. Ordinary MCP lists go over private
# stdio, not this mirror of provider-only options.
MAX_OPTIONS = 96 * 1024
MAX_EXTRA = 2 * 1024 * 1024
EFFORTS = ("low", "medium", "high", "xhigh", "max")
SEARCH = ("web_search", "web_fetch")
_TOOL_SEARCH = frozenset(
    {"tool_search_tool_regex", "tool_search_tool_bm25", "tool_search_tool"}
)
_HOSTED = re.compile(
    r"(web_search|web_fetch|code_execution|tool_search_tool_regex|tool_search_tool_bm25)_([0-9]{8})"
)
_ADAPTIVE_ONLY = re.compile(
    r"claude-(?:sonnet-5-5|opus-5-5|fable-5(?:-[12])?)(?:-[0-9]{8})?(?:\[[^]]+\])?$"
)
_EFFORT = (None, *EFFORTS)
_CLIENT_BUILTINS = {
    "bash_20250124": "bash",
    "computer_20250124": "computer",
    "computer_20251124": "computer",
    "memory_20250818": "memory",
    "text_editor_20250124": "str_replace_editor",
    "text_editor_20250429": "str_replace_based_edit_tool",
    "text_editor_20250728": "str_replace_based_edit_tool",
}
_CALLERS = frozenset(
    {
        "direct",
        "code_execution_20250825",
        "code_execution_20260120",
        "code_execution_20260521",
    }
)


def caller_version(kind):
    # The service reports the 20260120 caller for both current tool versions.
    return "code_execution_20260120" if kind == "code_execution_20260521" else kind


def tool_caller(value):
    if value is None or value == {"type": "direct"}:
        return None
    check(
        isinstance(value, dict)
        and value.keys() == {"type", "tool_id"}
        and isinstance(value["type"], str)
        and value["type"] in _CALLERS - {"direct"}
        and isinstance(value["tool_id"], str)
        and re.fullmatch(r"srvtoolu_[A-Za-z0-9_-]{1,160}", value["tool_id"]),
        "Invalid programmatic tool caller",
    )
    return value


def check(ok, msg):
    if not ok:
        raise ValueError(msg)


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def cache_policy(v):
    # Official CLI environment blocks can declare global scope. This is
    # metadata only, never authority to share a prompt across terminals.
    ttl = v.get("ttl") if isinstance(v, dict) else None
    check(
        isinstance(v, dict)
        and v.get("type") == "ephemeral"
        and set(v) <= {"type", "ttl", "scope"}
        and ("scope" not in v or v["scope"] == "global")
        and (ttl is None or isinstance(ttl, str) and ttl.strip() in ("5m", "1h")),
        "Invalid cache_control. Use ephemeral with 5m or 1h TTL.",
    )
    if ttl is None:
        return {"type": "ephemeral"}
    return {"type": "ephemeral", "ttl": ttl.strip()}


def _cache_points(body):
    """Validate only protocol metadata, never fields inside tool arguments."""
    points = []

    def collect(blocks, parent=None):
        if not isinstance(blocks, list):
            return
        for i, block in enumerate(blocks):
            if isinstance(block, dict) and block.get("cache_control") is not None:
                policy = cache_policy(block["cache_control"])
                points.append((parent, i, policy, block.get("type")))

    collect(body.get("tools"), "tools")
    collect(body.get("system"), "system")
    messages = body.get("messages")
    if isinstance(messages, list):
        for n, msg in enumerate(messages):
            if isinstance(msg, dict):
                collect(msg.get("content"), n)
    if body.get("cache_control") is not None:
        points.append((None, None, cache_policy(body["cache_control"]), None))
    return points


def native_cache_layout(body):
    """Let Claude Code own breakpoints, including those in resumed history.

    The CLI inserts its own system and message markers after parsing our input.
    An earlier caller marker can put 5m before 1h, or accumulate on every turn.
    Respect a short TTL without opting a user into higher-priced 1h writes.
    """
    points = _cache_points(body)
    short = any(policy.get("ttl", "5m") == "5m" for _, _, policy, _ in points)
    return _layout(body, points, native=True), short


def cache_layout(body):
    """Normalize caller breakpoints in provider order without copying media."""
    return _layout(body, _cache_points(body), native=False)


def _layout(body, points, *, native):
    if not points:
        return body
    messages = body.get("messages")
    remaining = sum(
        typ not in ("thinking", "redacted_thinking") for _, _, _, typ in points
    )
    updated = body.copy()
    copied = set()
    short = False
    for parent, i, policy, typ in points:
        # Prefer the newest useful boundaries. Never increase a requested
        # TTL, which could change cache-write charges on a real provider.
        if native or typ in ("thinking", "redacted_thinking"):
            policy = None
        else:
            remaining -= 1
            if remaining >= 4:
                policy = None
            elif policy.get("ttl") != "1h":
                short = True
                continue
            elif short:
                policy = {"type": "ephemeral", "ttl": "5m"}
            else:
                continue
        if parent is None:
            if policy is None:
                updated.pop("cache_control", None)
            else:
                updated["cache_control"] = policy
            continue
        if parent not in copied:
            if type(parent) is int:
                if updated["messages"] is messages:
                    updated["messages"] = list(messages)
                m = messages[parent]
                updated["messages"][parent] = {**m, "content": list(m["content"])}
            else:
                updated[parent] = list(body[parent])
            copied.add(parent)
        blocks = (
            updated["messages"][parent]["content"]
            if type(parent) is int
            else updated[parent]
        )
        item = blocks[i] = blocks[i].copy()
        if policy is None:
            item.pop("cache_control", None)
        else:
            item["cache_control"] = policy
    return updated


def output(body):
    cfg = body.get("output_config", {})
    check(
        isinstance(cfg, dict) and set(cfg) <= {"format", "effort", "task_budget"},
        "Unsupported output_config",
    )
    effort = cfg.get("effort")
    check(effort in _EFFORT, "Unsupported effort")
    formats = [
        normalize_format(f)
        for f in (
            cfg.get("format"),
            body.get("response_format"),
            body.get("output_format"),
        )
        if f is not None
    ]
    check(
        not formats or all(f == formats[0] for f in formats),
        "Conflicting output formats",
    )
    return effort, formats[0] if formats else None


def _scope(value):
    # Identity and authentication are always managed by the installed CLI.
    # Use the caller's optional opaque ID only to partition local histories.
    if value is None:
        return None
    check(
        isinstance(value, dict) and set(value) <= {"user_id"},
        "Expected metadata.user_id",
    )
    name = value.get("user_id")
    check(
        name is None or (isinstance(name, str) and len(name) <= 2048),
        "Invalid metadata.user_id",
    )
    return name or None


def _container(value):
    """A provider container selector, never a local VM or command."""

    def identifier(v):
        return isinstance(v, str) and re.fullmatch(r"[0-9A-Za-z_.-]{1,256}", v)

    if isinstance(value, str):
        check(identifier(value), "Invalid container ID")
        return value
    check(
        isinstance(value, dict)
        and set(value) <= {"id", "skills"}
        and (value.get("id") is None or identifier(value["id"])),
        "Invalid container",
    )
    skills = value.get("skills")
    if skills is not None:
        check(isinstance(skills, list) and len(skills) <= 8, "Invalid container skills")
        for skill in skills:
            check(
                isinstance(skill, dict)
                and set(skill) <= {"skill_id", "type", "version"}
                and skill.get("type") in ("custom", "anthropic")
                and identifier(skill.get("skill_id"))
                and ("version" not in skill or identifier(skill["version"])),
                "Invalid container skill reference",
            )
    return value


def _controls(body, tokens, deepseek):
    extra = {}
    if body.get("container") is not None:
        check(not deepseek, "DeepSeek does not support provider containers")
        extra["container"] = _container(body["container"])
    for k in ("temperature", "top_p"):
        if body.get(k) is not None:
            v = body[k]
            check(
                type(v) in (int, float) and 0 <= v <= 1 and math.isfinite(v),
                f"{k} must be between 0 and 1",
            )
            extra[k] = v
    if body.get("top_k") is not None:
        k = body["top_k"]
        check(
            type(k) is int and 0 <= k <= 2**31 - 1,
            "top_k must be a non-negative integer",
        )
        extra["top_k"] = k
    if body.get("stop_sequences") is not None:
        values = body["stop_sequences"]
        check(
            isinstance(values, list)
            and len(values) <= 256
            and all(isinstance(s, str) and s for s in values),
            "Invalid stop_sequences",
        )
        if values:
            extra["stop_sequences"] = values
    for k, allowed in (
        ("service_tier", ("auto", "standard_only")),
        ("speed", ("standard", "fast")),
    ):
        if body.get(k) is not None:
            check(body[k] in allowed, f"Invalid {k}")
            extra[k] = body[k]
    region = body.get("inference_geo")
    if region is not None:
        check(
            isinstance(region, str) and re.fullmatch("[a-z][a-z0-9_-]{0,31}", region),
            "Invalid inference_geo",
        )
        extra["inference_geo"] = region
    if body.get("cache_control") is not None:
        extra["cache_control"] = cache_policy(body["cache_control"])
    ctx = body.get("context_management")
    if ctx is not None:
        check(
            isinstance(ctx, dict)
            and set(ctx) <= {"edits"}
            and isinstance(ctx.get("edits", []), list)
            and all(
                isinstance(row, dict)
                and row.get("type")
                in (
                    "clear_tool_uses_20250919",
                    "clear_thinking_20251015",
                    "compact_20260112",
                )
                for row in ctx.get("edits", [])
            ),
            "Invalid context_management.edits",
        )
        if ctx:
            extra["context_management"] = ctx
    diagnostics = body.get("diagnostics")
    if diagnostics is not None:
        check(
            isinstance(diagnostics, dict)
            and set(diagnostics) <= {"previous_message_id"}
            and (
                diagnostics.get("previous_message_id") is None
                or (
                    isinstance(diagnostics["previous_message_id"], str)
                    and len(diagnostics["previous_message_id"]) <= 256
                )
            ),
            "Invalid diagnostics",
        )
        extra["diagnostics"] = diagnostics
    thinking = body.get("thinking")
    if thinking is not None:
        check(isinstance(thinking, dict), "Invalid thinking")
        kind = thinking.get("type", "adaptive")
        check(kind in ("adaptive", "enabled", "disabled"), "Invalid thinking.type")
        allowed = {"type"}
        if kind == "enabled":
            allowed.add("budget_tokens")
            budget = thinking.get("budget_tokens")
            check(
                type(budget) is int and 1024 <= budget < tokens,
                "thinking.budget_tokens must be at least 1024 and below max_tokens",
            )
        if kind != "disabled":
            allowed.add("display")
            check(
                thinking.get("display", "summarized")
                in ("summarized", "omitted", "updates"),
                "Invalid thinking.display",
            )
        check(set(thinking) <= allowed, "Unexpected thinking option")
        extra["thinking"] = {**thinking, "type": kind}
    if deepseek:
        check(
            not thinking or thinking.get("type") == "disabled",
            "DeepSeek Flash uses disabled thinking in this slot",
        )
        extra["thinking"] = {"type": "disabled"}
    return extra


def _hosted(t, kind, name):
    """Provider-managed tools have no local executable or MCP permissions."""
    if kind in ("web_search", "web_search_preview", "google_search"):
        kind = "web_search_20250305"
    match = _HOSTED.fullmatch(kind)
    check(match is not None, "Unsupported server tool type")
    base = match[1]
    name = name or base
    check(
        name == base or (base in _TOOL_SEARCH and name == "tool_search_tool"),
        "Unexpected server tool name",
    )
    allowed = {"name", "type", "cache_control", "allowed_callers", "defer_loading"}
    if base in SEARCH:
        allowed.update(("max_uses", "allowed_domains", "blocked_domains"))
        allowed.update(
            ("user_location",)
            if base == "web_search"
            else ("citations", "max_content_tokens")
        )
        check(
            not ("allowed_domains" in t and "blocked_domains" in t),
            "Choose either allowed_domains or blocked_domains",
        )
        for k in ("allowed_domains", "blocked_domains"):
            if k in t:
                check(
                    isinstance(t[k], list)
                    and all(isinstance(x, str) and x.strip() for x in t[k]),
                    "Expected a domain list",
                )
        for k in ("max_uses", "max_content_tokens"):
            if k in t:
                check(
                    type(t[k]) is int and t[k] > 0,
                    "Positive server tool limit required",
                )
        if "user_location" in t:
            check(isinstance(t["user_location"], dict), "Invalid search location")
        if "citations" in t:
            check(isinstance(t["citations"], dict), "Invalid web fetch citations")
    check(set(t) <= allowed, "Unsupported server tool fields")
    check(
        "defer_loading" not in t or isinstance(t["defer_loading"], bool),
        "Invalid defer_loading",
    )
    return {**t, "type": kind, "name": name}


def _client_builtin(t, kind):
    """Describe a client-run tool to the CLI's MCP bridge, never to a local shell."""
    name = _CLIENT_BUILTINS[kind]
    check(t.get("name") == name, f"Expected {name} for {kind}")
    allowed = {
        "type",
        "name",
        "cache_control",
        "allowed_callers",
        "defer_loading",
        "input_examples",
    }
    string = {"type": "string"}
    required = []
    if name == "bash":
        description = (
            "Ask the client to run command in its shell, or set restart to true."
        )
        props = {"command": string, "restart": {"type": "boolean"}}
    elif name == "computer":
        allowed.update(("display_width_px", "display_height_px", "display_number"))
        width, height = t.get("display_width_px"), t.get("display_height_px")
        check(
            all(type(v) is int and 0 < v <= 65535 for v in (width, height)),
            "Computer tool requires positive display dimensions",
        )
        display = t.get("display_number")
        check(
            "display_number" not in t or (type(display) is int and display >= 0),
            "Invalid display_number",
        )
        description = f"Ask the client to act on its {width} by {height} pixel display"
        if display is not None:
            description += f" number {display}"
        description += ". Coordinates are [x, y] in full screenshot pixels. Use text for keys or typing."
        actions = [
            "key",
            "hold_key",
            "type",
            "cursor_position",
            "mouse_move",
            "left_mouse_down",
            "left_mouse_up",
            "left_click",
            "left_click_drag",
            "right_click",
            "middle_click",
            "double_click",
            "triple_click",
            "scroll",
            "wait",
            "screenshot",
        ]
        pair = {
            "type": "array",
            "items": {"type": "integer", "minimum": 0},
            "minItems": 2,
            "maxItems": 2,
        }
        props = {
            "action": {"type": "string", "enum": actions},
            "coordinate": pair,
            "start_coordinate": pair,
            "text": string,
            "duration": {"type": "number", "minimum": 0},
            "scroll_amount": {"type": "integer", "minimum": 1},
            "scroll_direction": {
                "type": "string",
                "enum": ["up", "down", "left", "right"],
            },
        }
        if kind == "computer_20251124":
            allowed.add("enable_zoom")
            check(type(t.get("enable_zoom", False)) is bool, "Invalid enable_zoom")
            if t.get("enable_zoom"):
                actions.append("zoom")
                props["region"] = {**pair, "minItems": 4, "maxItems": 4}
                description += " For zoom use region [x1, y1, x2, y2]."
        required = ["action"]
    else:
        commands = ["view", "create", "str_replace", "insert"]
        if kind == "text_editor_20250124":
            commands.append("undo_edit")
        description = (
            "Ask the client to view path, create it with file_text, replace old_str with "
            "new_str, or insert new_str after insert_line. view_range uses inclusive line numbers."
        )
        if kind == "text_editor_20250728":
            allowed.add("max_characters")
            if "max_characters" in t:
                limit = t["max_characters"]
                check(type(limit) is int and limit > 0, "Invalid max_characters")
                description += f" Views are limited to {limit} characters."
        props = {
            "command": {"type": "string", "enum": commands},
            "path": {"type": "string", "minLength": 1},
            "view_range": {
                "type": "array",
                "items": {"type": "integer"},
                "minItems": 2,
                "maxItems": 2,
            },
            "file_text": string,
            "old_str": string,
            "new_str": string,
            "insert_line": {"type": "integer", "minimum": 0},
        }
        required = ["command", "path"]
        if name == "memory":
            commands.extend(["delete", "rename"])
            description = (
                "Ask the client to manage memory under /memories. Use file_text to create, "
                "old_str and new_str for replacement, insert_line and insert_text to insert, "
                "old_path and new_path to rename. Otherwise specify path."
            )
            props.update(insert_text=string, old_path=string, new_path=string)
            required = ["command"]
    check(set(t) <= allowed, f"Unsupported fields for {kind}")
    check(
        t.get("allowed_callers", ["direct"]) == ["direct"],
        "Client-side built-ins require direct calls",
    )
    schema = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        schema["required"] = required
    return _client(
        {
            **{
                k: t[k]
                for k in (
                    "name",
                    "cache_control",
                    "allowed_callers",
                    "defer_loading",
                    "input_examples",
                )
                if k in t
            },
            "description": f"{kind}. {description}",
            "input_schema": schema,
        }
    )


def valid_builtin_arguments(tool, args):
    """Check action-specific fields after the tool's object schema passed."""
    if tool["name"] == "bash":
        return bool(args.get("command", "").strip() or args.get("restart"))
    if tool["name"] == "computer":
        width, height = tool["display_width_px"], tool["display_height_px"]
        for pair in ("coordinate", "start_coordinate"):
            if pair in args:
                x, y = args[pair]
                if x >= width or y >= height:
                    return False
        action = args["action"]
        if action == "zoom":
            if "region" not in args:
                return False
            x, y, x2, y2 = args["region"]
            return x < x2 <= width and y < y2 <= height
        if action in ("key", "type", "hold_key") and not args.get("text"):
            return False
        if action in ("hold_key", "wait") and "duration" not in args:
            return False
        if action == "scroll":
            return "scroll_amount" in args and "scroll_direction" in args
        return action not in ("mouse_move", "left_click_drag") or "coordinate" in args
    needed = {
        "create": ("file_text",),
        "str_replace": ("old_str",),
        "insert": ("insert_line", "new_str"),
    }
    if tool["name"] == "memory":
        needed["insert"] = ("insert_line", "insert_text")
        paths = {"old_path", "new_path"} if args["command"] == "rename" else {"path"}
        if args.keys() & {"path", "old_path", "new_path"} != paths:
            return False
        for key in paths:
            path = args[key]
            if args["command"] == "view" and path in ("/memories", "/memories/"):
                continue
            if not path.startswith("/memories/") or not path.isprintable():
                return False
            if any(c in path for c in ("\\", "%", ":")) or any(
                segment.rstrip(" .") == "" for segment in path.split("/")[2:]
            ):
                return False
    return all(field in args for field in needed.get(args["command"], ()))


@lru_cache(maxsize=16)
def _builtin_contract(spec):
    # These schemas come exclusively from _client_builtin. Do not share
    # caller-supplied schemas, examples, arguments or output between requests.
    return contracts.prepare(json.loads(spec))


def _client(t):
    if t.get("type") == "function":
        check(
            set(t) <= {"type", "function", "cache_control"}
            and isinstance(t.get("function"), dict),
            "Invalid function definition",
        )
        fn = t["function"]
        check(
            set(fn) <= {"name", "description", "parameters", "strict"},
            "Unsupported function fields",
        )
        t = {
            "name": fn.get("name"),
            "description": fn.get("description", ""),
            "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
            **{k: fn[k] for k in ("strict",) if k in fn},
            **{k: t[k] for k in ("cache_control",) if k in t},
        }
    check(
        set(t)
        <= {
            "type",
            "name",
            "description",
            "input_schema",
            "cache_control",
            "strict",
            "input_examples",
            "allowed_callers",
            "defer_loading",
            "eager_input_streaming",
        },
        "Unsupported client tool fields",
    )
    schema = t.get("input_schema")
    check(
        isinstance(schema, dict)
        and schema.get("type") == "object"
        and isinstance(t.get("description", ""), str),
        "Expected object input_schema and text description",
    )
    for k in ("strict", "defer_loading", "eager_input_streaming"):
        check(k not in t or isinstance(t[k], bool), f"{k} must be boolean")
    if "input_examples" in t:
        check(
            isinstance(t["input_examples"], list)
            and all(isinstance(x, dict) for x in t["input_examples"]),
            "Invalid input_examples",
        )
    if "allowed_callers" in t:
        callers = t["allowed_callers"]
        check(
            isinstance(callers, list)
            and 1 <= len(callers) <= len(_CALLERS)
            and all(isinstance(x, str) and x in _CALLERS for x in callers)
            and len(set(callers)) == len(callers),
            "Invalid allowed_callers",
        )
    if t.get("strict"):
        schema = normalize_schema(schema)
    return {k: v for k, v in t.items() if k not in ("type", "input_schema")} | {
        "input_schema": schema
    }


def _definitions(body):
    tools = body.get("tools", [])
    check(
        isinstance(tools, list) and len(tools) <= contracts.MAX_TOOL_DEFINITIONS,
        f"Invalid tools (limit {contracts.MAX_TOOL_DEFINITIONS})",
    )
    functions, definitions, strict, hosted = {}, {}, {}, set()
    advanced = False
    for t in tools:
        check(isinstance(t, dict), "Invalid tool")
        kind = t.get("type", "custom")
        check(isinstance(kind, str), "Invalid tool type")
        builtin = kind in _CLIENT_BUILTINS
        local = builtin or kind in ("custom", "function")
        if builtin:
            v = _client_builtin(t, kind)
        else:
            v = _client(t) if local else _hosted(t, kind, t.get("name"))
        name = v.get("name")
        check(
            isinstance(name, str)
            and re.fullmatch(r"(?:[A-Za-z0-9_-]{1,64}|mcp__[A-Za-z0-9_-]{1,123})", name)
            and name not in definitions,
            "Invalid or duplicate tool name",
        )
        if "cache_control" in v:
            cache_policy(v["cache_control"])
        if local:
            functions[name] = {
                "name": name,
                "description": v.get("description", ""),
                "inputSchema": v["input_schema"],
            }
            if builtin or v.get("strict"):
                strict[name] = v["input_schema"]
            advanced |= bool(set(v) - {"name", "description", "input_schema"})
        else:
            hosted.add(name)
            advanced = True
        definitions[name] = v
    if any(t.get("defer_loading") for t in definitions.values()):
        # The unmodified Claude Code client supplies a local ToolSearch
        # function and a deferred placeholder, without a hosted search tool.
        check(
            _TOOL_SEARCH & hosted or "ToolSearch" in functions,
            "defer_loading requires a search tool",
        )
    return functions, definitions, strict, hosted, advanced


def _choice(body, names, extra, model, effort):
    c = body.get("tool_choice", {"type": "auto"})
    check(
        isinstance(c, dict) and set(c) <= {"type", "name", "disable_parallel_tool_use"},
        "Invalid tool_choice",
    )
    ty = c.get("type")
    check(ty in ("auto", "none", "any", "tool"), "Invalid tool_choice.type")
    check(
        type(c.get("disable_parallel_tool_use", False)) is bool,
        "disable_parallel_tool_use must be boolean",
    )
    check("name" not in c or ty == "tool", "Only named tool_choice can specify name")
    if ty == "tool":
        check(
            isinstance(c.get("name"), str) and c["name"] in names,
            "Choose a declared tool",
        )
    if ty in ("any", "tool"):
        check(names, "Forced tool choice requires declared tools")
        check(
            not _ADAPTIVE_ONLY.fullmatch(model),
            "tool_choice_incompatible: model requires automatic tool choice",
        )
        check(
            extra.get("thinking", {}).get("type", "disabled") == "disabled",
            "tool_choice_incompatible: disable thinking or use auto/none",
        )
        check(
            not (model.startswith("claude-haiku-5-5") and effort in ("xhigh", "max")),
            "tool_choice_incompatible: Haiku effort too high",
        )
        extra["thinking"] = {"type": "disabled"}
    check(
        ty != "none" or "disable_parallel_tool_use" not in c,
        "Parallel setting is not valid with tool_choice none",
    )
    if ty != "auto" or (names and c.get("disable_parallel_tool_use")):
        extra["tool_choice"] = c.copy()
    return c


def configure(
    req, body, fmt, deepseek, declared_tools=None, *, removed_tools=frozenset()
):
    extra = _controls(body, req.tokens, deepseek)
    container = extra.get("container")
    req.container_id = container.get("id") if isinstance(container, dict) else container
    req.container_skills = (
        container.get("skills") if isinstance(container, dict) else None
    )
    if fmt:
        extra["output_config"] = {"format": fmt}
    budget = body.get("output_config", {}).get("task_budget")
    if budget is not None:
        check(
            isinstance(budget, dict)
            and budget.get("type") == "tokens"
            and set(budget) <= {"type", "total", "remaining"}
            and type(budget.get("total")) is int
            and 0 < budget["total"] <= 2**53
            and (
                "remaining" not in budget
                or (
                    type(budget["remaining"]) is int
                    and 0 <= budget["remaining"] <= budget["total"]
                )
            ),
            "Expected a token task_budget with positive total and optional remaining",
        )
        extra.setdefault("output_config", {})["task_budget"] = budget
    req.output_schema = fmt["schema"] if fmt else None
    req.show_thinking = (
        body.get("thinking", {}).get("type") in ("adaptive", "enabled")
        if body.get("thinking")
        else False
    )
    req.scope = _scope(body.get("metadata"))
    # The CLI registers the full client catalog for the session. An OpenAI
    # allowed_tools restriction is scoped to this generation only. Never
    # promote a tool named by the selector into a declaration.
    catalog = body if declared_tools is None else {"tools": declared_tools}
    req.tools, definitions, req.strict, req.hosted, advanced = _definitions(catalog)
    selected = definitions
    if declared_tools is not None:
        selected = _definitions(body)[1]
        check(
            selected and selected.keys() <= definitions.keys(),
            "Invalid allowed_tools subset",
        )
        for name, spec in selected.items():
            original = {
                k: v for k, v in definitions[name].items() if k != "cache_control"
            }
            check(
                original == {k: v for k, v in spec.items() if k != "cache_control"},
                "Allowed tool definition changed",
            )
    # Keep the original session/strict schemas but make the provider mirror
    # and the independent runtime call check use the same reduced set. A
    # removed tool may still finish its previous, ID-bound handoff.
    restricted = not selected.keys().isdisjoint(removed_tools)
    if restricted:
        selected = {k: v for k, v in selected.items() if k not in removed_tools}
        if any(t.get("defer_loading") for t in selected.values()):
            check(
                _TOOL_SEARCH & req.hosted & selected.keys()
                or ("ToolSearch" in selected and "ToolSearch" in req.tools),
                "Active deferred tools require a search tool",
            )
    req.allowed_tools = frozenset(selected)
    req.builtins = {
        tool["name"]: tool
        for tool in catalog.get("tools", [])
        if tool.get("type") in _CLIENT_BUILTINS
    }
    req.callers = {}
    provider = selected.get("code_execution", {}).get("type")
    for name, tool in selected.items():
        permitted = tool.get("allowed_callers")
        if not permitted or permitted == ["direct"] or name not in req.tools:
            continue
        callers = frozenset(caller_version(kind) for kind in permitted)
        check(
            not deepseek
            and provider
            and callers - {"direct"} == {caller_version(provider)},
            "Programmatic tools require a matching code_execution declaration",
        )
        req.callers[name] = callers
    req.public_names = {bridge_name(n): n for n in req.tools}
    check(len(req.public_names) == len(req.tools), "Ambiguous MCP tool names")
    req.choice = _choice(body, selected, extra, req.model, req.effort)
    if req.choice["type"] == "tool" and req.choice["name"] in req.tools:
        check(
            "direct" in req.callers.get(req.choice["name"], ("direct",)),
            "tool_choice cannot force a programmatic-only tool",
        )
        extra["tool_choice"]["name"] = PREFIX + bridge_name(req.choice["name"])
    # The CLI registers only MCP tools. When the wire schema needs provider
    # fields absent from MCP, mirror that same list with the exact MCP names.
    if advanced or declared_tools is not None or restricted:
        extra["tools"] = [
            {**t, "name": PREFIX + bridge_name(name)} if name in req.tools else t
            for name, t in selected.items()
        ]
    # Moving or rotating a breakpoint is not a change to callable tools.
    # Compare only their functional definition when matching a conversation.
    stable = (
        {
            name: {k: x for k, x in t.items() if k != "cache_control"}
            for name, t in definitions.items()
        }
        if advanced or req.builtins
        else {}
    )
    # Keep a versioned built-in distinct from a custom function with the
    # same generated schema. Its action checks must survive a handoff.
    for name, tool in req.builtins.items():
        stable[name]["type"] = tool["type"]
    req.definitions = (
        stable
        if req.hosted
        or any(
            set(t) - {"name", "description", "input_schema"} for t in stable.values()
        )
        else None
    )
    req.extra = encode(extra) if extra else ""
    extra_bytes = len(req.extra.encode())
    check(
        extra_bytes <= MAX_EXTRA,
        "Generation options and extended tool schemas exceed 2 MiB. Reduce the enabled tools or schema size.",
    )
    if extra_bytes > MAX_OPTIONS:
        check(
            "tools" in extra
            and len(encode({k: v for k, v in extra.items() if k != "tools"}).encode())
            <= MAX_OPTIONS,
            "Generation options excluding the tool catalog exceed 96 KiB",
        )
    req.contract = (
        contracts.prepare(req.output_schema) if req.output_schema is not None else None
    )
    req.strict = {
        name: (
            _builtin_contract(encode(schema))
            if name in req.builtins
            else contracts.prepare(schema)
        )
        for name, schema in req.strict.items()
    }
