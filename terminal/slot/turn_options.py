"""Translate allow-listed generation options. Never take CLI flags or env from HTTP."""

import hashlib
import json
import math
import re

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
_HOSTED = re.compile(
    r"(web_search|web_fetch|code_execution|tool_search_tool_regex|tool_search_tool_bm25)_([0-9]{8})"
)
_ADAPTIVE_ONLY = re.compile(
    r"claude-(?:sonnet-5-5|opus-5-5|fable-5(?:-[12])?)(?:-[0-9]{8})?(?:\[[^]]+\])?$"
)
_EFFORT = (None, *EFFORTS)


def check(ok, msg):
    if not ok:
        raise ValueError(msg)


def encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def cache_policy(v):
    check(
        isinstance(v, dict)
        and v.get("type") == "ephemeral"
        and set(v) <= {"type", "ttl"}
        and v.get("ttl", "5m") in ("5m", "1h"),
        "Invalid cache_control. Use ephemeral with 5m or 1h TTL.",
    )
    return v.copy()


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
    default = "tool_search_tool" if base.startswith("tool_search_tool_") else base
    name = name or default
    check(name == default, "Unexpected server tool name")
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
    check(
        t.get("allowed_callers", ["direct"]) == ["direct"],
        "Client functions support direct calls only",
    )
    if t.get("strict"):
        schema = normalize_schema(schema)
    return {k: v for k, v in t.items() if k not in ("type", "input_schema")} | {
        "input_schema": schema
    }


def _definitions(body):
    tools = body.get("tools", [])
    check(isinstance(tools, list) and len(tools) <= 256, "Invalid tools (limit 256)")
    functions, definitions, strict, hosted = {}, {}, {}, set()
    advanced = False
    for t in tools:
        check(isinstance(t, dict), "Invalid tool")
        kind = t.get("type", "custom")
        check(isinstance(kind, str), "Invalid tool type")
        local = kind in ("custom", "function")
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
            if v.get("strict"):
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
            "tool_search_tool" in hosted or "ToolSearch" in functions,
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


def configure(req, body, fmt, deepseek, declared_tools=None):
    extra = _controls(body, req.tokens, deepseek)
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
    req.allowed_tools = frozenset(selected)
    req.public_names = {bridge_name(n): n for n in req.tools}
    check(len(req.public_names) == len(req.tools), "Ambiguous MCP tool names")
    req.choice = _choice(body, selected, extra, req.model, req.effort)
    if req.choice["type"] == "tool" and req.choice["name"] in req.tools:
        extra["tool_choice"]["name"] = PREFIX + bridge_name(req.choice["name"])
    # The CLI registers only MCP tools. When the wire schema needs provider
    # fields absent from MCP, mirror that same list with the exact MCP names.
    if advanced or declared_tools is not None:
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
        if advanced
        else {}
    )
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
        name: contracts.prepare(schema) for name, schema in req.strict.items()
    }
