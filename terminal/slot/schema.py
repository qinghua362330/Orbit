"""Validate requests before reserving a CLI session or writing a turn."""

import hashlib
import json
import re
from itertools import chain

import media
from turn_options import (
    OPTIONS,
    PREFIX,
    bridge_name,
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
THOUGHT_BLOCKS = frozenset({"thinking", "redacted_thinking"})


def append_message(messages, message):
    """Group adjacent parts of one turn, including split parallel tool replies."""
    if not messages or messages[-1]["role"] != message["role"]:
        messages.append(message)
        return
    before, after = messages[-1]["content"], message["content"]
    # Normalize text boundaries the same way as a single content array.
    if (
        before[-1]["type"] == after[0]["type"] == "text"
        and "cache_control" not in before[-1]
        and "cache_control" not in after[0]
    ):
        before[-1]["text"] += after[0]["text"]
        before.extend(after[1:])
    else:
        before.extend(after)


def validate_import(messages, *, include_last=False):
    """Only complete user/assistant pairs may seed a new Messages session."""
    check(
        3 <= len(messages) <= 4097 and len(messages) % 2 == 1,
        "Send complete user/assistant pairs followed by a new user turn",
    )
    pending = set()
    seen = set()
    history = messages if include_last else messages[:-1]
    for index, message in enumerate(history):
        role = "assistant" if index % 2 else "user"
        check(message["role"] == role, "History must start with a user turn")
        visible = False
        for block in message["content"]:
            kind = block["type"]
            if kind in THOUGHT_BLOCKS:
                continue
            if kind == "tool_use":
                key = block["id"]
                check(
                    re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key)
                    and key not in seen
                    and re.fullmatch(
                        r"(?:[A-Za-z0-9_-]{1,64}|mcp__[A-Za-z0-9_-]{1,123})",
                        block["name"],
                    ),
                    "Invalid or duplicate tool in history",
                )
                seen.add(key)
                pending.add(key)
            elif kind == "tool_result":
                key = block["tool_use_id"]
                check(key in pending, "Unmatched or repeated tool result in history")
                pending.remove(key)
            else:
                check(
                    kind in ("text", "image", "document"),
                    "Hosted history requires its original session",
                )
                if role == "user":
                    check(not pending, "Supply all tool results before user content")
            visible = True
        check(visible, "Missing visible assistant content in history")
        if role == "user":
            check(not pending, "Missing tool results in history")
    check(not pending, "A pending tool requires its original session")


def _tool_content(value, native_ttls):
    if isinstance(value, str):
        return value
    check(
        isinstance(value, list) and all(isinstance(v, dict) for v in value),
        "Invalid tool result content",
    )
    if native_ttls is not None:
        # A nested result image can carry its own breakpoint. It must not
        # survive a fork, change history identity or modify tool arguments.
        cleaned = []
        for block in value:
            if "cache_control" in block:
                policy = block["cache_control"]
                if policy is not None:
                    native_ttls.add(cache_policy(policy).get("ttl", "5m"))
                block = {k: v for k, v in block.items() if k != "cache_control"}
            cleaned.append(block)
        value = cleaned
    if not value or all(v.get("type") == "text" for v in value):
        return text(value)
    result = []
    for v in value:
        if v.get("type") == "tool_reference":
            name = v.get("tool_name")
            check(
                set(v) == {"type", "tool_name"}
                and isinstance(name, str)
                and re.fullmatch(
                    r"(?:[A-Za-z0-9_-]{1,64}|mcp__[A-Za-z0-9_-]{1,123})", name
                ),
                "Invalid tool reference",
            )
            result.append({"type": "tool_reference", "tool_name": name})
        elif v.get("type") == "image":
            result.append(media.normalize_block(v))
        else:
            result.append({"type": "text", "text": text([v])})
    return result


def bridge_content(parts, tools):
    """Project typed references only at the MCP/CLI boundary.

    Never rewrite the transcript used for history keys. A previously unknown
    reference can become declared in a later tool search.
    """
    if not isinstance(parts, list) or not any(
        p["type"] == "tool_reference" for p in parts
    ):
        return parts
    content = []
    seen = set()
    for part in parts:
        if part["type"] != "tool_reference":
            content.append(part)
            continue
        name = part["tool_name"]
        if name in tools and name not in seen:
            seen.add(name)
            content.append({"type": "text", "text": PREFIX + bridge_name(name)})
    return content


def _resolve_references(messages, tools):
    """A ToolSearch result can name a declaration, never define or run a tool.

    MCP result content does not have an Anthropic tool_reference variant.
    Translate only declared names into their bridge names for the CLI and
    bind the original selection to the matching, outstanding ToolSearch ID.
    """
    current = {}
    loaded = set()
    for i, msg in enumerate(messages):
        if msg["role"] != "user":
            continue
        for block in msg["content"]:
            if block["type"] != "tool_result" or not isinstance(block["content"], list):
                continue
            parts = block["content"]
            references = [p for p in parts if p["type"] == "tool_reference"]
            if not references:
                continue
            key = block["tool_use_id"]
            check(
                not block["is_error"]
                and "ToolSearch" in tools
                and (
                    (not i and len(messages) == 1)
                    or (
                        i
                        and messages[i - 1]["role"] == "assistant"
                        and any(
                            b["type"] == "tool_use"
                            and b["id"] == key
                            and b["name"] == "ToolSearch"
                            for b in messages[i - 1]["content"]
                        )
                    )
                ),
                "Tool references require a successful ToolSearch",
            )
            names = {p["tool_name"] for p in references if p["tool_name"] in tools}
            check(
                names or len(references) != len(parts),
                "ToolSearch did not reference any declared tool",
            )
            loaded.update(names)
            # Even if every unlisted reference was discarded in favor of
            # accompanying text, this must still be a real ToolSearch result.
            if i == len(messages) - 1:
                current[key] = names
    return current, loaded


def normalize(m, *, native_ttls=None):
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
            item = {k: v for k, v in b.items() if k != "cache_control"}
            if (
                t == "thinking"
                and isinstance(item.get("signature"), str)
                and item["signature"]
            ):
                # A signature-only stream has no thinking deltas. Clients can
                # omit its empty string. Keep every supplied byte of either field.
                item.setdefault("thinking", "")
            blocks.append(item)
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
                    "content": _tool_content(b.get("content", ""), native_ttls),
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


def _system_prompt(parts, turn_notes=()):
    # Check the aggregate (including separators) before joining. A large
    # string containing a single non-BMP character can otherwise expand 4x.
    remaining = MAX_SYSTEM_BYTES
    error = f"Combined system prompt exceeds {MAX_SYSTEM_BYTES} UTF-8 bytes"
    for part in chain(parts, (note for _, note in turn_notes)):
        check("\x00" not in part, "System prompt must not contain NUL (U+0000)")
        check(len(part) <= remaining, error)
        try:
            remaining -= len(part.encode())
        except UnicodeEncodeError:
            raise ValueError("System prompt must be valid UTF-8") from None
        check(remaining >= 0, error)
        remaining -= 2  # Next part, if present, is preceded by two newlines.
    return "\n\n".join(parts)


def _attach_turn_notes(messages, notes):
    """Keep per-turn context in history, not in the process's launch options.

    The CLI stream accepts user content while an MCP call is suspended. As
    with the upstream reminder fallback, keep the extra text outside the
    untrusted tool result. Never synthesize an additional user turn.
    """
    for index, value in notes:
        check(
            index < len(messages) and messages[index]["role"] == "user",
            "A turn-specific system message needs a user turn",
        )
        note = value.strip()
        if not note:
            continue
        if not (
            note.startswith("<system-reminder>") and note.endswith("</system-reminder>")
        ):
            note = f"<system-reminder>\n{note}\n</system-reminder>"
        parts = messages[index]["content"]
        parts.append({"type": "text", "text": note})


def _results_first(messages):
    """Stable partition, without guessing, renumbering or manufacturing IDs."""
    for message in messages:
        if message["role"] != "user":
            continue
        parts = message["content"]
        seen_content = False
        for block in parts:
            if block["type"] != "tool_result":
                seen_content = True
            elif seen_content:
                parts.sort(key=lambda item: item["type"] != "tool_result")
                break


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


_SENT_AT = re.compile(r"\[Message sent-at: [^\[\]\r\n]{1,512}\]\Z")
_THREAD = re.compile(
    r"THREAD ID - Your current thread ID is: ([\w-]{1,128})\.", re.ASCII
)


def alma_context(messages):
    """Bind client-specific reply formatting to a labelled Alma thread.

    Tool replies carry no thread header. Walk back through only complete
    tool responses to the last ordinary user message. A negative count
    distinguishes a native handoff, which still needs its pending IDs.
    """
    count = None
    for msg in reversed(messages):
        if msg["role"] != "user":
            continue
        parts = msg["content"]
        if parts and all(b["type"] == "tool_result" for b in parts):
            if count is None:
                count = -1
            continue
        if not parts or parts[0]["type"] != "text":
            return None
        value = parts[0]["text"]
        if value.startswith("[Context: <reminder>Authoritative Local DateTime:"):
            match = _THREAD.search(value)
            if match and value.find("[Message sent-at: ", match.end()) != -1:
                return match[1], count or 0
            return None
        if not (
            len(parts) == 1
            and value.startswith("<tool_response>")
            and value.endswith("</tool_response>")
        ):
            return None
        n = value.count("<tool_response>")
        if (
            not 1 <= n <= 32
            or n != value.count("</tool_response>")
            or n != 1 + value.count("</tool_response>\n<tool_response>")
        ):
            return None
        if count is None:
            count = n
    return None


def _alma_followup(message, results):
    """Extract only the last complete Alma question after a failed handoff.

    Check the raw block boundaries before normalize() joins text. The archive
    still verifies the owner, profile, full history and timeout separately.
    """
    parts = message.get("content")
    if message.get("role") != "user" or not isinstance(parts, list):
        return None
    i = len(results)
    if i + 2 > len(parts) or any(b["type"] != "tool_result" for b in parts[:i]):
        return None
    if {b["tool_use_id"] for b in parts[:i]} != results.keys():
        return None
    if any(b["type"] != "text" for b in parts[i:]):
        return None
    thread = None
    while i < len(parts):
        start = i
        context = parts[i]["text"]
        if not context.startswith("[Context: <reminder>Authoritative Local DateTime:"):
            return None
        match = _THREAD.search(context)
        if not match or (thread is not None and match[1] != thread):
            return None
        thread = match[1]
        i += 1
        # With memory enabled Alma prepends the context to its memory block
        # instead of the timestamp. The latter then occupies its own block.
        if (
            "]\n\n## " in context
            and i < len(parts)
            and _SENT_AT.fullmatch(parts[i]["text"])
        ):
            i += 1
        elif not _SENT_AT.search(context):
            return None
        if i >= len(parts):
            return None
        question = parts[i]["text"].strip()
        if not question or question.startswith(
            ("<system-reminder>", "[Context:", "[Message sent-at:")
        ):
            return None
        i += 1
    # Earlier unanswered questions stay in the client history digest. Never
    # replay their instructions as a new request to the terminal.
    return [{"type": "text", "text": text(parts[start:])}]


class Request:
    @property
    def live_results(self):
        """Historical results must never enter the running tool bridge."""
        return {} if self.import_history else self.results

    def search_catalog(self):
        """Only compare catalogs on the rare, signed-in client search path."""
        definitions = self.definitions or {}
        return {
            name: digest(
                [
                    self.tools.get(name),
                    {
                        key: value
                        for key, value in definitions.get(name, {}).items()
                        if key not in ("name", "input_schema", "description")
                        or name in self.hosted
                    },
                ]
            )
            for name in self.tools.keys() | self.hosted
        }

    def _profiles(self, system, body):
        stable = profile_prompt(system, body.get("system"))
        geo = body.get("inference_geo")
        profile = session_profile(self.model, stable, self.tools, self.effort)
        if self.definitions is not None or self.scope or geo:
            profile = digest([profile, self.definitions, self.scope, geo])
        scope = None
        if "ToolSearch" in self.tools:
            scope = digest(
                ["tool-search-v1", self.model, stable, self.effort, self.scope, geo]
            )
        return profile, scope

    def __init__(
        self,
        b,
        *,
        deepseek=False,
        prepare=False,
        declared_tools=None,
        native_cache=False,
        per_turn_system=False,
        allow_interleaved_results=False,
        known_launch=None,
    ):
        self.affinity = None
        self.import_history = False
        self.echo_prefix = None
        self.alma = self.echo_binding = self.client_prefix = None
        self.settled_prefix = None
        self.tool_echo = None
        self.joined_last_user = False
        self.timeout_prompt = None
        self.refresh_tools = False
        self.references = {}
        self.loaded_tools = set()
        self.search_scope = self.search_catalog_keys = None
        check(isinstance(b, dict), "Expected JSON object")
        original = b
        unknown = (
            set(b) - OPTIONS - {"model", "messages", "max_tokens", "system", "stream"}
        )
        check(not unknown, "Unsupported fields: " + ", ".join(sorted(unknown))[:140])
        self.short_cache = False
        if native_cache:
            b, self.short_cache = native_cache_layout(b)
            # An outer Claude Code may request progress updates via its own
            # beta header. The native slot negotiates headers independently.
            # Omit progress text instead of exposing reasoning summaries.
            thinking = b.get("thinking")
            if isinstance(thinking, dict) and thinking.get("display") == "updates":
                b = {**b, "thinking": {**thinking, "display": "omitted"}}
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
        opening_parts = len(system_parts)
        # Only the opening instructions belong to the process. In particular a
        # model fallback may append a new system message AFTER both results.
        # Record its position until split user/tool messages have been joined.
        turn_notes = []
        messages = []
        if not prepare:
            check(
                isinstance(b.get("messages"), list) and b["messages"],
                "Expected nonempty messages",
            )
            # A resumed Claude Code client keeps old effort markers in the
            # transcript and appends an empty marker for the current effort.
            # A conflicting setting on the active turn still fails validation.
            native_ttls = set() if native_cache else None
            markers = []
            last_assistant = -1
            saw_result = False
            user_inputs = 0
            for index, m in enumerate(b["messages"]):
                if (
                    isinstance(m, dict)
                    and m.get("role") == "system"
                    and (
                        "output_config" in m
                        or (native_cache and set(m) == {"role", "content"})
                    )
                ):
                    scoped = m.get("output_config", {})
                    check(
                        set(m) <= {"role", "content", "output_config"}
                        and isinstance(scoped, dict)
                        and set(scoped) <= {"effort"},
                        "Unsupported system marker",
                    )
                    effort = scoped.get("effort")
                    check(
                        effort in (None, "low", "medium", "high", "xhigh", "max"),
                        "Invalid system effort",
                    )
                    if effort:
                        markers.append((index, effort, last_assistant))
                    extra = text(m.get("content"))
                    if (
                        extra
                        and messages
                        and (per_turn_system or last_assistant >= 0 or saw_result)
                    ):
                        # A control between the call and its result must travel
                        # with the result, never between two members of a batch.
                        target = len(messages) - (messages[-1]["role"] == "user")
                        turn_notes.append((target, extra))
                    elif extra:
                        system_parts.append(extra)
                else:
                    message = normalize(m, native_ttls=native_ttls)
                    if message["role"] == "assistant":
                        last_assistant = index
                        user_inputs = 0
                    else:
                        user_inputs += any(
                            part["type"] != "tool_result" for part in message["content"]
                        )
                        if last_assistant < 0 and not saw_result:
                            saw_result = any(
                                part["type"] == "tool_result"
                                for part in message["content"]
                            )
                    self.joined_last_user = user_inputs > 1
                    append_message(messages, message)
            if native_ttls:
                self.short_cache |= "5m" in native_ttls
            if markers:
                latest, effort, before_update = markers[-1]
                self.effort = self.effort or effort
                update = (
                    native_cache
                    and before_update >= 0
                    and b["messages"][latest].get("content") == []
                )
                check(
                    all(
                        value == self.effort or (update and index < before_update)
                        for index, value, _ in markers
                    ),
                    "Changing effort requires a new session",
                )
        self.system = _system_prompt(system_parts, turn_notes)
        if (
            native_cache
            or per_turn_system
            or allow_interleaved_results
            or len(messages) > 1
        ):
            _results_first(messages)
        configure(self, b, fmt, deepseek, declared_tools)
        self.scope_digest = (
            digest(["slot-scope-v1", self.scope]) if self.scope else None
        )
        self.profile, self.search_scope = self._profiles(self.system, b)
        if known_launch and len(messages) == 1 and len(system_parts) > opening_parts:
            # A UUID-only continuation omits the assistant turn that usually
            # distinguishes a new marker from a repeated launch instruction.
            # Prefer the original interpretation. Never move top-level system.
            def matches(profile, search):
                return profile == known_launch[0] or bool(
                    search and search == known_launch[1]
                )

            if not matches(self.profile, self.search_scope):
                alternate = self._profiles(system, b)
                if matches(*alternate):
                    self.system = system
                    self.profile, self.search_scope = alternate
                    turn_notes[:0] = [
                        (0, item) for item in system_parts[opening_parts:]
                    ]
        _attach_turn_notes(messages, turn_notes)

        if prepare:
            self.messages = []
            self.results = {}
            self.prompt = None
            return
        self.references, self.loaded_tools = _resolve_references(messages, self.tools)
        if self.references:
            self.search_catalog_keys = self.search_catalog()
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
                    "content": media.mcp_content(
                        bridge_content(k["content"], self.tools), normalized=True
                    ),
                    "isError": k["is_error"],
                }
            self.prompt = followup or None
            if (
                native_cache
                and len(messages) >= 3
                and followup
                and self.results.keys()
                == {v["id"] for v in messages[-2]["content"] if v["type"] == "tool_use"}
            ):
                self.timeout_prompt = _alma_followup(
                    original["messages"][-1], self.results
                )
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
