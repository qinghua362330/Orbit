"""Local gateway. In native mode only the official CLI deals with upstream authentication."""

import argparse
import contextlib
import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import admission
import privacy
import quota
import resident
from archive import Archive
from browserlogin import Login, UNMANAGED
from meter import UsageLedger
from official import CLI_SHA, CLI_VERSION, IntegrityError, OfficialCLI
from openai_compat import Adapter
from proxy_bridge import cli_proxy
from proxyenv import clear as clear_proxy
from proxyenv import valid as valid_proxy
from proxyenv import write as write_proxy
from runtime import Failure, Slot
from schema import (
    DEEPSEEK_MODEL,
    INFERENCE_PATHS,
    MODELS,
    THOUGHT_BLOCKS,
    Request,
    alma_context,
    check,
    digest,
    import_seed,
    json_chunks,
    normalize,
    plain_conversation,
    validate_import,
)
from turn_options import OPTIONS

MAX_SESSIONS = 128
MAX_RESPONSE_CATALOG = 2 * 1024 * 1024
MAX_RESPONSE_CATALOGS = 32
MAX_RESPONSE_CATALOG_BYTES = 8 * 1024 * 1024
PUBLIC_TOOL_ID = re.compile(r"toolu_[a-f0-9]{32}")
ADMIN_CONTROLS = frozenset(
    {"/v1/telemetry", "/v1/quota", "/v1/subscription", "/v1/capacity", "/v1/dispatch"}
)
# Smaller single-model and non-persistent fixtures keep the legacy budget.
STANDBY_TARGET = 2


def _invalid_number(_):
    raise ValueError("Invalid JSON number")


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate key")
    return value


def selectors(headers, owner):
    """Distinguish durable internal UUIDs from opaque client routing labels."""
    values = {}
    for key in ("x-session-id", "x-conversation-id", "x-claude-code-session-id"):
        rows = headers.get_all(key, [])
        check(len(rows) <= 1, "Duplicate session selector")
        if rows:
            check(
                re.fullmatch(r"[A-Za-z0-9._:@+-]{1,128}", rows[0]),
                "Invalid session selector",
            )
            values[key] = rows[0]
    check(len(set(values.values())) <= 1, "Conflicting session selectors")
    if not values:
        return None, None
    session = values.get("x-session-id")
    if session and re.fullmatch(
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", session
    ):
        return session, None
    # A label is for disambiguating matching history, never an instruction
    # to load the most recent user prompt or a path supplied by a caller.
    return None, digest(["slot-affinity-v1", owner, next(iter(values.values()))])


def _message_digest(previous, message):
    # Match schema.digest byte-for-byte. Only a bounded, single text block
    # uses the one-shot encoder. Large or structured blocks stay streaming.
    blocks = message["content"]
    if (
        len(blocks) == 1
        and blocks[0].get("type") == "text"
        and isinstance(blocks[0].get("text"), str)
        and len(blocks[0]["text"]) <= 4096
        and blocks[0].keys() == {"type", "text"}
        and message.keys() == {"role", "content"}
        and message["role"] in ("user", "assistant")
        and isinstance(previous, str)
        and len(previous) <= 64
    ):
        raw = json.dumps(
            [previous, message],
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        return hashlib.sha256(raw.encode()).hexdigest()
    return digest([previous, message])


def history_key(messages, previous="", *, visible=False):
    # Rolling digest supports both full transcripts and latest response IDs,
    # without a second in-memory copy of the entire session.
    for m in messages:
        # Moving an ephemeral breakpoint cannot change conversation identity.
        # Exclude only block metadata, never a tool argument named cache_control.
        blocks = m["content"]
        if visible or any("cache_control" in block for block in blocks):
            clean = []
            for block in blocks:
                if visible and block["type"] in THOUGHT_BLOCKS:
                    continue
                v = {k: x for k, x in block.items() if k != "cache_control"}
                if v["type"] == "text" and clean and clean[-1]["type"] == "text":
                    clean[-1]["text"] += v["text"]
                else:
                    clean.append(v)
            m = {"role": m["role"], "content": clean}
        previous = _message_digest(previous, m)
    return previous


def _visible_key(messages, previous="", public=None):
    if public or any(
        b["type"] in THOUGHT_BLOCKS for m in messages for b in m["content"]
    ):
        return history_key(messages, public or previous, visible=True)
    return None


def history_keys(messages, previous="", public=None):
    """Keep the v1 digest and, only when needed, a visible-only alternative."""
    return history_key(messages, previous), _visible_key(messages, previous, public)


def _ordered_results(message, expected):
    """A private equality view, never a replacement for the client's content."""
    blocks = message["content"]
    count = len(expected)
    if message["role"] != "user" or count < 2 or len(blocks) < count:
        return None
    # A reminder, image or queued question can accompany a complete batch.
    # Only sort the leading receipts. Keep the entire tail in the digest in
    # the exact order it arrived, never as part of a tool's returned data.
    batch = blocks if len(blocks) == count else blocks[:count]
    tail = blocks[count:]
    if any(b["type"] != "tool_result" for b in batch) or any(
        b["type"] not in ("text", "image") for b in tail
    ):
        return None
    ids = {b["tool_use_id"] for b in batch}
    if (
        len(ids) != count
        or ids != set(expected)
        or not all(PUBLIC_TOOL_ID.fullmatch(key) for key in ids)
    ):
        return None
    ordered = sorted(batch, key=lambda b: b["tool_use_id"])
    ordered.extend(tail)
    return {**message, "content": ordered}


def _ordered_history(messages):
    # Completion order and retained client order can differ across batches.
    # Keep assistant blocks, mixed user content and every result byte intact.
    tail = None
    eligible = False
    for index in range(1, len(messages)):
        msg, prior = messages[index], messages[index - 1]
        if prior["role"] != "assistant" or len(msg["content"]) < 2:
            continue
        ids = [b["id"] for b in prior["content"] if b["type"] == "tool_use"]
        ordered = _ordered_results(msg, ids)
        if not ordered:
            continue
        eligible = True
        if ordered != msg:
            if tail is None:
                start = index
                tail = messages[start:]
            tail[index - start] = ordered
    if tail is None:
        exact, visible = history_keys(messages)
        return exact, visible, exact if eligible else None
    # Both chains have the same v1 prefix. Hash that part just once, even
    # when a large attachment precedes a tiny pair of reordered results.
    shared = history_key(messages[:start])
    exact = history_key(messages[start:], shared)
    return exact, _visible_key(messages), history_key(tail, shared)


def _handoff_context(slot, owner, req, epoch, *, explicit):
    # Verify the owner and settings. The caller must prove the complete
    # batch, including any mapping back to the original IDs. _find retires
    # expired or interrupted processes before any result can be delivered.
    # Callers must also prove the launch profile (or a verified ToolSearch
    # expansion) and the transcript. No alternate digest is a durable index.
    return bool(
        slot.owner == owner
        and slot.path == req.path
        and slot.scope_digest == req.scope_digest
        and slot.tokens == req.tokens
        and slot.login_epoch == epoch
        and slot.phase == "waiting_tool"
        and (slot.affinity == req.affinity or (explicit and not req.affinity))
    )


def _same_handoff(slot, owner, req, epoch, *, explicit):
    return (
        _handoff_context(slot, owner, req, epoch, explicit=explicit)
        and slot.pending.keys() == req.results.keys()
    )


def _same_ordered_prefix(slot, req):
    return bool(
        req.ordered_prefix
        and req.ordered_prefix in (getattr(slot, "pending_order", None) or ())
    )


def _matches_ordered(slot, owner, req, epoch, now, *, explicit=False):
    return (
        _same_ordered_prefix(slot, req)
        and slot.profile == req.profile
        and slot.deadline > now
        and _same_handoff(slot, owner, req, epoch, explicit=explicit)
    )


def _echo_binding(req, count):
    return digest(["alma-v1", req.affinity, req.scope_digest, req.alma[0], count])


def _alma_text_calls(text):
    """Reproduce Alma's JSON-in-text Bash echo, never execute or dispatch it.

    The client serializes each call on its own line and fills one optional
    flag. Reject other tools, duplicate keys, unsupported inputs, examples
    in code fences and truncated replies. Preserve every intervening byte.
    """
    start, end = "<tool_call>", "</tool_call>"
    if (
        not text.endswith(end)
        or "\x60" in text
        or not 1 <= text.count(start) <= 32
        or text.count(start) != text.count(end)
    ):
        return None
    decoder = json.JSONDecoder(
        object_pairs_hook=_unique_object, parse_constant=_invalid_number
    )
    segments = []
    pos = count = 0
    while pos < len(text):
        offset = text.find(start, pos)
        if offset == -1:
            return None
        if offset > pos:
            segments.append(text[pos:offset])
        pos = offset + len(start)
        while pos < len(text) and text[pos] in " \t\r\n":
            pos += 1
        try:
            call, pos = decoder.raw_decode(text, pos)
        except (ValueError, RecursionError):
            return None
        while pos < len(text) and text[pos] in " \t\r\n":
            pos += 1
        if not (
            text.startswith(end, pos)
            and isinstance(call, dict)
            and call.keys() == {"name", "arguments"}
            and call["name"] == "Bash"
        ):
            return None
        pos += len(end)
        args = call["arguments"]
        if not (
            isinstance(args, dict)
            and args.keys() <= {"command", "description", "timeout_ms"}
            and all(
                isinstance(args.get(k), str) and args[k]
                for k in ("command", "description")
            )
        ):
            return None
        fields = {"command": args["command"], "description": args["description"]}
        if "timeout_ms" in args:
            timeout = args["timeout_ms"]
            if type(timeout) is not int or not 1000 <= timeout <= 600000:
                return None
            fields["timeout_ms"] = timeout
        fields["run_in_background"] = False
        encoded = json.dumps(
            {"name": "Bash", "arguments": fields},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if re.search(r"[\ud800-\udfff]", encoded):
            return None
        segments.append(start + encoded + end)
        count += 1
    # While running, Alma separates text and tool parts with a newline.
    # On the next user turn it omits whitespace-only parts between calls.
    text = "\n".join(segments)
    settled = "\n".join(p for p in segments if p.strip())
    return text, count, settled


def _alma_render(text):
    # Only a single complete trailing notification is display metadata.
    # In particular, do not trim even one whitespace character from prose.
    start, end = "<alma_notification>", "</alma_notification>"
    if start not in text and end not in text:
        return _alma_text_calls(text)
    body, _, suffix = text.partition(start)
    if (
        not body.strip()
        or body.endswith("\x60")
        or not suffix.endswith(end)
        or "<tool_call>" in body
        or end in body
    ):
        return None
    note = suffix[: -len(end)]
    if (
        not note.strip()
        or "<" in note
        or ">" in note
        or len(note) > 1000
        or len(note.encode("utf-16-le")) > 2000
    ):
        return None
    return body, 0, body


def _advance(history, previous, *, signed=True):
    """Roll full, visible and latest-signature views without trusting input."""
    head, public, last = previous
    exact, visible = history_keys(history, head, public)
    latest = None
    if signed and public:
        if any(b["type"] in THOUGHT_BLOCKS for b in history[-1]["content"]):
            latest = history_key(history, public)
        elif last:
            latest = history_key(history, last)
    return exact, visible, latest


def _alma_echoes(req, history, previous, pending):
    """Keep the rendered chain separate from the original CLI reply chain."""
    if not req.alma:
        return (), None
    blocks = history[-1]["content"]
    rendered = None
    if (
        not pending
        and blocks
        and blocks[-1]["type"] == "text"
        and all(b["type"] in THOUGHT_BLOCKS for b in blocks[:-1])
    ):
        rendered = _alma_render(blocks[-1]["text"])
    if not rendered and not req.client_prefix:
        return (), None

    def display(text):
        reply = [*blocks[:-1], {**blocks[-1], "text": text}]
        return [history[0], {"role": "assistant", "content": reply}]

    count = -1 if pending else 0
    current = settled = history
    if rendered:
        text, count, stored = rendered
        current = display(text)
        settled = current if stored == text else display(stored)
    base = req.client_prefix or previous
    heads = _advance(current, base)
    binding = _echo_binding(req, count)
    keys = set(heads) - {None}
    rows = [(binding, key, *heads, 0) for key in keys]
    # A bounded second chain covers the whole tool step. Do not enumerate
    # arbitrary combinations of edited whitespace or missing messages.
    prior = req.settled_prefix if req.alma[1] > 0 else None
    if not pending and (prior or settled is not current):
        final = _advance(settled, prior or base)
        rows.extend((binding, key, *final, 1) for key in set(final) - keys - {None})
    handoff = None
    if pending:
        original = tool_echo(history, req.tools, *base[:2])
        handoff = (binding, original or (heads, set()))
    return rows, handoff


# Alma 0.4.3048 fills these optional flags without publishing their defaults.
# Keep this local to echoed arguments. The model and CLI see the original schema.
_ALMA_FLAGS = {
    ("Bash", "run_in_background"): (
        False,
        {"command", "description"},
        {
            "command": {"type": "string", "minLength": 1},
            "description": {"type": "string", "minLength": 1},
            "timeout_ms": {"type": "integer", "minimum": 1000, "maximum": 600000},
        },
    ),
    ("Glob", "includeStats"): (
        True,
        {"pattern"},
        {
            "pattern": {"type": "string", "minLength": 1},
            "path": {"type": "string", "default": "."},
            "limit": {
                "type": "integer",
                "default": 200,
                "exclusiveMinimum": 0,
                "maximum": 2000,
            },
        },
    ),
    ("Write", "create_directories"): (
        True,
        {"file_path", "content"},
        {"file_path": {"type": "string"}, "content": {"type": "string"}},
    ),
    ("Edit", "replace_all"): (
        False,
        {"file_path", "old_string"},
        {
            "file_path": {"type": "string"},
            "old_string": {"type": "string", "minLength": 1},
            "new_string": {"type": "string", "default": ""},
        },
    ),
}


def _echo_default(block, schema, key, value):
    props = schema["properties"]
    spec = props.get(key)
    if not isinstance(spec, dict):
        return False
    if "default" in spec:
        # JSON true differs from 1, even in a nested object.
        return value == spec["default"] and digest(value) == digest(spec["default"])
    flag = _ALMA_FLAGS.get((block["name"], key))
    if not flag or value is not flag[0] or spec != {"type": "boolean"}:
        return False
    _, required, fields = flag
    return (
        schema.get("type") == "object"
        and schema.get("additionalProperties") is False
        and set(schema.get("required", [])) == required
        and props.keys() == fields.keys() | {key}
        and all(
            isinstance(props[k], dict)
            and {a: b for a, b in props[k].items() if a != "description"} == field
            for k, field in fields.items()
        )
        and all(
            isinstance(block["input"].get(k), str)
            and len(block["input"][k]) >= fields[k].get("minLength", 0)
            for k in required
        )
    )


def tool_echo(messages, tools, previous="", public=None):
    """Build alternate digests only for the current tool handoff.

    Some clients materialize JSON Schema defaults before echoing tool_use.
    Compare their history without just those values, and separately remember
    which ones were explicit. A caller may add defaults, never drop arguments.
    The original request, tool input and v1 archive format remain untouched.
    """
    if not messages or messages[-1]["role"] != "assistant":
        return None
    explicit = set()
    blocks = []
    for block in messages[-1]["content"]:
        if block["type"] == "tool_use" and block["name"] in tools:
            schema = tools[block["name"]]["inputSchema"]
            props = schema.get("properties")
            required = schema.get("required", [])
            if (
                isinstance(props, dict)
                and isinstance(required, list)
                and all(isinstance(name, str) for name in required)
            ):
                required = set(required)
                args = {}
                for key, value in block["input"].items():
                    if key not in required and _echo_default(block, schema, key, value):
                        explicit.add((block["id"], key))
                    else:
                        args[key] = value
                block = {**block, "input": args}
        blocks.append(block)
    # Some clients omit old thinking blocks on the next turn, then echo
    # the current tool response with its new signature intact. Neither
    # the all-signed nor the all-visible digest describes that history.
    mixed = public and any(b["type"] in THOUGHT_BLOCKS for b in blocks)
    if not explicit and not mixed:
        return None
    message = {"role": "assistant", "content": blocks}
    history = [*messages[:-1], message]
    keys = history_keys(history, previous, public)
    if mixed:
        keys += (history_key(history, public),)
    return keys, explicit


def matches_search_expansion(slot, owner, req, prefix, epoch, *, explicit=False):
    """Accept only newly discovered definitions from this exact live handoff."""
    if not (
        slot.pending_search
        and req.references
        and req.path == "/v1/messages"
        and (prefix or explicit)
        and _same_handoff(slot, owner, req, epoch, explicit=explicit)
    ):
        return False
    ids, scope, known = slot.pending_search
    if req.search_scope != scope or not req.references.keys() <= ids:
        return False
    incoming = req.search_catalog_keys
    added = incoming.keys() - known.keys()
    return bool(
        added
        and known.items() <= incoming.items()
        and added <= set().union(*req.references.values())
        and all(
            (req.definitions or {}).get(n, {}).get("defer_loading") is True
            for n in added
        )
        and (
            not prefix
            or prefix in (slot.prefix, slot.visible_prefix, slot.latest_signed_prefix)
            or _same_ordered_prefix(slot, req)
            or (req.tool_echo and _matches_echo_digest(slot, req))
        )
    )


def matches_tool_echo(slot, owner, req, *, client=False):
    """The alternate digest is usable only by the original waiting process."""
    if not (
        req.tool_echo
        and slot.pending
        and slot.phase == "waiting_tool"
        and slot.pending.keys() == req.results.keys()
        and slot.owner == owner
        and slot.path == req.path
        and slot.profile == req.profile
        and slot.scope_digest == req.scope_digest
        and (not req.affinity or req.affinity == slot.affinity)
    ):
        return False
    return _matches_echo_digest(slot, req, client=client)


def _matches_echo_digest(slot, req, *, client=False):
    """Call only after checking ownership, route, settings and the full batch."""
    keys, supplied = req.tool_echo
    if client:
        if not slot.pending_client or slot.pending_client[0] != req.echo_binding:
            return False
        original, sent = slot.pending_client[1]
    else:
        original, sent = slot.pending_echo or (
            (slot.prefix, slot.visible_prefix),
            set(),
        )
    # Compare only the exact incoming digest. Stripping incoming thinking
    # would also accept an altered signature. Never drop an explicit value.
    if sent == supplied:
        return keys[0] in original[2:]  # Only the mixed signature can differ.
    return keys[0] in original and sent < supplied


def input_digest(req, prefix, latest):
    # Transport options can change on a retry. Never keep an extra prompt.
    return digest([req.path, req.scope_digest, prefix, latest])


def _response_catalog(tools):
    """Cache only an already validated top-level Responses tool declaration."""
    if not tools:
        return None
    raw = bytearray()
    for chunk in json_chunks(tools):
        if len(raw) + len(chunk) > MAX_RESPONSE_CATALOG:
            return None
        raw.extend(chunk)
    return bytes(raw)


def _trim_response_catalogs(saved):
    # Called in commit order with the registry locked. Evict only the
    # optional hint, never the session, its ID or a pending operation.
    left = MAX_RESPONSE_CATALOG_BYTES
    count = MAX_RESPONSE_CATALOGS
    for slot in reversed(saved.values()):
        raw = getattr(slot, "response_catalog", None)
        if raw:
            if not count or len(raw) > left:
                slot.response_catalog = None
            else:
                count -= 1
                left -= len(raw)


class DispatchPaused(Failure):
    """Terminal owner has paused new API work. Existing handoffs can finish."""

    def __init__(self):
        super().__init__(403, "An administrator paused API dispatch for this slot.")


class Gateway(ThreadingHTTPServer):
    # The accept backlog also serves status, billing and control requests.
    # The execution limit is applied separately under the session lock.
    request_queue_size = 64

    def __init__(
        self,
        users,
        base_url,
        port,
        tool_timeout,
        deepseek_key=None,
        meter_path=None,
        history_dir=None,
        official=None,
        expected_proxy=UNMANAGED,
    ):
        if not users or not all(isinstance(k, str) and k for k in users):
            raise ValueError("Missing local key")
        if base_url is not None and not re.fullmatch(
            r"http://127\.0\.0\.1:[0-9]+", base_url
        ):
            raise ValueError("Only a loopback mock is supported")
        if base_url is None and len(users) != 1:
            raise ValueError("Live modes are scoped to one local owner")
        if deepseek_key is not None and (base_url or not valid_key(deepseek_key)):
            raise ValueError("Invalid or conflicting DeepSeek configuration")
        # There is no map from gateway keys to upstream secrets.
        self.users = frozenset(digest(k) for k in users)
        self.base_url = base_url
        self.official = official
        self.deepseek_key = deepseek_key
        # The owner's native Claude Code login runs in this guest's own browser
        # and lives in the guest HOME. Only one may be outstanding at a time.
        self.login_epoch = 0
        self.control_lock = threading.Lock()
        self.login = Login(
            official=official,
            expected_proxy=expected_proxy,
            on_confirmed=self._refresh_signed_in_standby,
            on_account_change=self._refresh_signed_in_standby,
        )
        self.mode = "demo" if base_url else "deepseek" if deepseek_key else "live"
        self.quota = quota.Cache(self.login.home if self.mode == "live" else None)
        # Only a managed, pinned native CLI may contribute passive observations.
        # A direct egress (expected_proxy=None) is still a managed launch.
        self.passive_quota = (
            self.quota
            if self.mode == "live"
            and official is not None
            and expected_proxy is not UNMANAGED
            else None
        )
        self.login.capacity_cache = self.passive_quota
        self.resources_due = 0
        self.models = (DEEPSEEK_MODEL,) if deepseek_key else MODELS
        self.discovered_models = ()
        self.reaper = ThreadPoolExecutor(max_workers=2, thread_name_prefix="slot-close")
        self.timeout_tools = tool_timeout
        self.lock = threading.Lock()
        self.saved = {}
        self.running = set()
        self.archive = None
        self.dispatch = None
        self.seat_limit = None
        self.retiring = {}
        self.closing = False
        self.resident = None
        self.pool = None
        self.refresh_after = 0
        self.refill = None
        self.meter = UsageLedger(meter_path)
        self.meter_errors = 0
        try:
            if history_dir is not None:
                self.archive = Archive(history_dir, self.mode)
                if self.passive_quota is not None:
                    self.dispatch = admission.Dispatch(self.archive.conn)
            super().__init__(("127.0.0.1", port), Handler)
        except BaseException:
            self.meter.close()
            if self.archive:
                self.archive.close()
            self.reaper.shutdown(wait=True)
            raise

    def _reap(self, action):
        future = self.reaper.submit(action)
        if self.pool:
            future.add_done_callback(lambda _: self.pool.changed.set())
        return future

    def _retire(self, slot, reason=None):
        # Called under the gateway lock. A new CLI for this exact session must
        # wait for its former process group to finish, but unrelated calls do not.
        if self.archive and slot.pending:
            # A waiting or delivering row cannot be claimed without its live
            # process. Always reap it after an error, counted by the archive.
            with contextlib.suppress(Failure):
                self.archive.interrupt(slot, reason)
        self.saved.pop(slot.id, None)
        future = self._reap(slot.close)
        if self.archive and slot.version:
            self.retiring[slot.id] = future
        return future

    def _make_room(self, owner, standby):
        if len(self.saved) + len(self.running) < MAX_SESSIONS:
            return
        if standby:
            raise Failure(429, "No capacity for a standby terminal")
        # Persisted conversations can leave the memory cache without losing
        # reservations on disk. Never evict live handoffs or another owner.
        eligible = [
            s
            for s in self.saved.values()
            if s.owner == owner
            and not s.pending
            and (
                s.standby
                or (self.archive and s.version)
                or (not s.reserved and not s.name)
            )
        ]
        if not eligible:
            raise Failure(429, "Session limit reached")

        def priority(s):
            if self.archive and s.version and (not s.terminal or s.cooling):
                return 0
            return 1 if s.standby else 2

        self._retire(min(eligible, key=priority))

    def _check_expired_tool(self, owner, req, prefix, identity=None):
        # Only an exact, expired batch of pure results is provably gone.
        # A mismatched ID, partial batch or ambiguous lookup is still a
        # conflict. Separate Alma follow-up text is handled before _find.
        if (
            self.archive
            and req.results
            and prefix
            and not req.prompt
            and req.messages[-2]["role"] == "assistant"
            and req.results.keys()
            == {b["id"] for b in req.messages[-2]["content"] if b["type"] == "tool_use"}
            and (expired := self.archive.timed_out_tool(owner, req, prefix))
            and (identity is None or expired == identity)
        ):
            # Once a follow-up consumed this handoff it is a duplicate,
            # even if the original row is still marked tool_timeout.
            self.archive.check_input(
                owner, digest(["alma-timeout-v1", expired]), req.affinity
            )
            raise Failure(
                410,
                "Tool handoff expired. Check the existing tool result before continuing. Do not run the tool again.",
            )

    def known_launch(self, owner, identity):
        """A hint for parsing an incremental marker. Claim rechecks all state."""
        with self.lock:
            slot = self.saved.get(identity)
            if slot and slot.owner == owner:
                return slot.profile, slot.pending_search[
                    1
                ] if slot.pending_search else None
            if self.archive:
                with contextlib.suppress(Failure):
                    return self.archive.lookup(owner, identity)["profile"], None
        return None

    def response_catalog(self, owner, affinity, previous, metadata):
        """A parse hint only. Claim rechecks the live response and full profile."""
        if metadata is not None and not isinstance(metadata, dict):
            return None
        user = (metadata or {}).get("user_id")
        if user is not None and (not isinstance(user, str) or len(user) > 2048):
            return None
        scope = digest(["slot-scope-v1", user]) if user else None
        with self.lock:
            matches = [
                s
                for s in self.saved.values()
                if s.response_id == previous
                and s.owner == owner
                and s.path == "/v1/responses"
                and s.affinity == affinity
                and s.scope_digest == scope
                and s.login_epoch == self.login_epoch
            ]
            if len(matches) == 1 and matches[0].deadline > time.monotonic():
                return matches[0].response_catalog
        return None

    def _rekey_target(self, owner, req, identity, now):
        """Snapshot exactly one live batch. Called with the registry locked."""
        target = None
        for slot in self.saved.values():
            if (
                (identity and slot.id != identity)
                or not slot.pending
                or slot.profile != req.profile
                or slot.deadline <= now
                or slot.pending_programs
                or slot.pending_search
                or not _handoff_context(
                    slot, owner, req, self.login_epoch, explicit=bool(identity)
                )
            ):
                continue
            if target is not None or (not identity and not slot.unique_batch):
                return None
            target = (
                slot.id,
                slot.version,
                tuple(slot.pending),
                (slot.prefix, slot.visible_prefix, slot.latest_signed_prefix),
            )
        return target

    def _rekey_results(self, owner, req, identity, parent):
        """Resolve a client's complete synchronized ID replacement, never a lone result.

        The original CLI call order is verified by rebuilding the exact signed
        or visible prefix with just those IDs. No assistant input or tool output
        is rewritten in the history used by the client on later turns.
        """
        if (
            not (identity or req.affinity)
            or len(req.messages) < 3
            or req.references
            or req.previous_id
            or not 1 <= len(req.results) <= 32
            or any(
                PUBLIC_TOOL_ID.fullmatch(k)
                or not re.fullmatch(r"(?:call|toolu|tool)_[A-Za-z0-9_-]{1,120}", k)
                for k in req.results
            )
        ):
            return None
        message = req.messages[-2]
        calls = [b for b in message["content"] if b["type"] == "tool_use"]
        if message["role"] != "assistant" or len(calls) != len(req.results):
            return None
        ids = [b["id"] for b in calls]
        if (
            set(ids) != req.results.keys()
            or any(
                b["name"] not in req.tools or b["name"] == "ToolSearch" or "caller" in b
                for b in calls
            )
            or any(
                b["type"] == "tool_use" and b["id"] in req.results
                for m in req.messages[:-2]
                for b in m["content"]
            )
            or len({digest([b["name"], b["input"]]) for b in calls}) != len(ids)
        ):
            return None
        with self.lock:
            target = self._rekey_target(owner, req, identity, time.monotonic())
        if not target:
            return None
        original, prefixes = target[2:]
        if len(original) != len(ids) or not all(
            PUBLIC_TOOL_ID.fullmatch(k) for k in original
        ):
            return None
        mapping = dict(zip(ids, original, strict=True))
        content = [
            {**b, "id": mapping[b["id"]]} if b["type"] == "tool_use" else b
            for b in message["content"]
        ]
        restored = history_key([{**message, "content": content}], parent)
        if restored not in prefixes:
            return None
        return target, restored, {mapping[k]: v for k, v in req.results.items()}

    def _find(self, owner, req, identity, now, prefix, public, latest):
        explicit = identity is not None
        if identity and req.joined_last_user:
            raise Failure(
                409,
                "With X-Session-ID supply one new turn or the complete matching history.",
            )
        if req.previous_id:
            check(not identity, "Use one session selector")
            check(
                len(req.messages) == 1 and not req.joined_last_user,
                "Use only one new turn with previous_response_id",
            )
        if (
            not explicit
            and not prefix
            and not req.previous_id
            and req.results
            and req.affinity
            and self.mode == "live"
            and self.archive
            and len(req.messages) == 1
            and not req.prompt
            and not req.references
            and all(PUBLIC_TOOL_ID.fullmatch(key) for key in req.results)
        ):
            # A short reply carries the entire set of random public call IDs
            # but no transcript. The label alone never selects a session.
            # Resolve under the same lock as the one-shot delivery reservation.
            # Never guess across a supplied history, stale process or account.
            matches = [
                s.id
                for s in self.saved.values()
                if s.pending
                and s.pending.keys() == req.results.keys()
                and s.owner == owner
                and s.affinity == req.affinity
                and s.path == req.path
                and s.profile == req.profile
                and s.scope_digest == req.scope_digest
                and s.tokens == req.tokens
                and s.phase == "waiting_tool"
                and s.login_epoch == self.login_epoch
                and s.deadline > now
                and not s.pending_search
                and not s.pending_programs
            ]
            if len(matches) == 1:
                identity = matches[0]
        if not identity and (req.previous_id or prefix):
            if self.archive:
                if latest and prefix:
                    self.archive.check_input(
                        owner, input_digest(req, public or prefix, latest), req.affinity
                    )
                identity = self.archive.seek(owner, req, prefix)
                if not identity and (req.tool_echo or req.ordered_prefix):
                    matches = [
                        s.id
                        for s in self.saved.values()
                        if matches_tool_echo(s, owner, req)
                        or matches_tool_echo(s, owner, req, client=True)
                        or _matches_ordered(s, owner, req, self.login_epoch, now)
                    ]
                    if len(matches) == 1:
                        identity = matches[0]
            else:
                matches = [
                    s.id
                    for s in self.saved.values()
                    if s.owner == owner
                    and s.profile == req.profile
                    and s.path == req.path
                    and s.deadline > now
                    and (not req.affinity or req.affinity == s.affinity)
                    and (
                        s.response_id == req.previous_id
                        if req.previous_id
                        else prefix
                        in (s.prefix, s.visible_prefix, s.latest_signed_prefix)
                    )
                ]
                if len(matches) > 1:
                    raise Failure(
                        409,
                        "Multiple sessions match this history. Supply X-Session-ID.",
                    )
                identity = matches[0] if matches else None
            if not identity and prefix and req.references:
                matches = [
                    s.id
                    for s in self.saved.values()
                    if matches_search_expansion(s, owner, req, prefix, self.login_epoch)
                ]
                if len(matches) == 1:
                    identity = matches[0]
            if not identity:
                if (
                    self.mode == "live"
                    and self.archive
                    and req.path in INFERENCE_PATHS
                    and not req.previous_id
                    and not req.results
                ):
                    self.archive.check_import(owner, req, prefix, public or prefix)
                    req.import_seed = import_seed(req.messages, req.tools)
                    req.import_history = True
                    return None, None
                if req.results:
                    self._check_expired_tool(owner, req, prefix)
                    raise Failure(
                        409,
                        "No matching pending tool. Use the original session and tool IDs.",
                    )
                if req.previous_id:
                    raise Failure(
                        409,
                        "Unknown or consumed previous_response_id. Check the latest response.",
                    )
                raise Failure(
                    409,
                    "Unknown, expired or already used history. Send the latest complete history with matching tools and model.",
                )
        if not identity:
            return None, None

        if any(s.id == identity and s.owner == owner for s in self.running):
            raise Failure(409, "This session already has a turn in progress")
        prev = self.saved.get(identity)
        if prev and prev.owner != owner:
            raise Failure(409, "Session expired, busy or unknown")
        if prev and (
            prev.deadline <= now
            or (
                self.archive
                and prev.pending
                and (not prev.terminal or prev.terminal.process.poll() is not None)
            )
        ):
            if self.archive:
                self._retire(
                    prev, "tool_timeout" if prev.deadline <= now else "tool_interrupted"
                )
            prev = None
        if prev:
            head, profile, path = prev.prefix, prev.profile, prev.path
            visible = prev.visible_prefix
            latest_signed = prev.latest_signed_prefix
            row = None
        elif self.archive:
            self._check_expired_tool(owner, req, prefix, identity)
            row = self.archive.lookup(owner, identity)
            head, profile, path = row["prefix"], row["profile"], row["route"]
            visible = row["visible_prefix"]
            latest_signed = row["latest_signed_prefix"]
        else:
            raise Failure(409, "Session expired, busy or unknown")
        if getattr(req, "inherited_catalog", False) and (
            not prev
            or prev.response_id != req.previous_id
            or prev.response_catalog is not req.response_catalog
            or prev.login_epoch != self.login_epoch
            or prev.affinity != req.affinity
            or prev.scope_digest != req.scope_digest
        ):
            raise Failure(409, "Response context changed. Resend the original tools.")
        # The CLI receives only the newest input. A matching ID alone must
        # never import missing messages, change tools or switch protocols.
        expanded = head and (profile != req.profile or path != req.path)
        if expanded:
            if not prev or not matches_search_expansion(
                prev, owner, req, prefix, self.login_epoch, explicit=explicit
            ):
                raise Failure(409, "History or settings do not match this session")
        if prefix and prefix not in (head, visible, latest_signed):
            if req.echo_binding:
                req.client_prefix, req.settled_prefix = self.archive.echo_view(
                    identity, req.echo_binding, prefix
                )
            if req.client_prefix:
                return prev, row
            if prev and matches_tool_echo(prev, owner, req, client=True):
                req.client_prefix = (prefix, public, None)
            elif prev and (
                expanded
                or matches_tool_echo(prev, owner, req)
                or _matches_ordered(
                    prev, owner, req, self.login_epoch, now, explicit=explicit
                )
            ):
                # Continue the client's verified presentation on the next turn.
                req.echo_prefix = (prefix, public, None)
            else:
                raise Failure(409, "History or settings do not match this session")
        return prev, row

    def claim(
        self,
        owner,
        req,
        identity=None,
        *,
        preparing=False,
        standby=False,
        standby_epoch=None,
        request_id=None,
    ):
        # A replaced installation must not turn an intact conversation into
        # an interrupted one. Check before reserving a turn or writing intent.
        # A pending result still belongs to the already verified live process.
        followup = (
            not identity
            and not req.previous_id
            and self.mode == "live"
            and self.archive is not None
            and req.path == "/v1/messages"
            and req.timeout_prompt is not None
        )
        if self.official is not None and (not req.results or followup):
            try:
                self.official.check()
            except IntegrityError:
                raise Failure(503, "Claude Code integrity check failed") from None
        # Hash large attachments outside the lock shared with unrelated chats.
        req.import_history = False
        rekey = None
        req.ordered_prefix = None
        live_batch = self.mode == "live" and self.archive and req.results
        if live_batch and all(PUBLIC_TOOL_ID.fullmatch(k) for k in req.results):
            if len(req.messages) >= 5:
                prefix, public, req.ordered_prefix = _ordered_history(req.messages[:-1])
            else:
                prefix, public = history_keys(req.messages[:-1])
        elif live_batch and req.path == "/v1/messages" and len(req.messages) >= 3:
            # Both representations differ only in the last assistant turn.
            # Do not re-encode old attachments when checking a replacement.
            parent, visible = history_keys(req.messages[:-2])
            prefix, public = history_keys(req.messages[-2:-1], parent, visible)
            rekey = self._rekey_results(owner, req, identity, parent)
        else:
            prefix, public = history_keys(req.messages[:-1])
        req.echo_prefix = req.tool_echo = None
        req.alma = req.echo_binding = req.client_prefix = None
        req.settled_prefix = None
        if (
            req.affinity
            and not identity
            and not preparing
            and self.mode == "live"
            and self.archive
            and req.path == "/v1/messages"
        ):
            req.alma = alma_context(req.messages)
            if req.alma and prefix:
                req.echo_binding = _echo_binding(req, req.alma[1])
        if live_batch and not rekey and prefix and req.path == "/v1/messages":
            req.tool_echo = tool_echo(req.messages[:-1], req.tools)
            if not req.tool_echo and public:
                # A signed reply can match the mixed digest without adding defaults.
                req.tool_echo = ((prefix,), set())
        latest = None
        if (
            self.mode == "live"
            and self.archive
            and req.path in INFERENCE_PATHS
            and not preparing
            and not req.results
            and (identity or prefix)
        ):
            latest = history_key(req.messages[-1:])
        original_prompt = req.prompt
        deadline = time.monotonic() + resident.DRAIN_TIMEOUT
        waiting_epoch = None
        while True:
            with self.lock:
                if self.closing:
                    raise Failure(503, "Stopping")
                if waiting_epoch is not None and waiting_epoch != self.login_epoch:
                    raise Failure(
                        409, "Login changed while waiting. Check the account."
                    )
                if standby_epoch is not None and (
                    standby_epoch != self.login_epoch or not self._standby_needed()
                ):
                    # Demand, privacy or the account changed while parsing the preset.
                    return None
                now = time.monotonic()
                req.import_history = False
                req.import_seed = None
                req.prompt = original_prompt
                req.echo_prefix = req.client_prefix = req.settled_prefix = None
                if followup:
                    # Observe the same expiration boundary as _find, even
                    # between two background service_actions ticks.
                    for handoff in tuple(self.saved.values()):
                        if (
                            handoff.owner == owner
                            and handoff.pending
                            and handoff.deadline <= now
                        ):
                            self._retire(handoff, "tool_timeout")
                expired = followup and self.archive.timed_out_tool(owner, req, prefix)
                recovery = None
                if expired:
                    # Reserve one continuation per expired handoff. An automatic
                    # retry must never deliver results or start a second import.
                    recovery = digest(["alma-timeout-v1", expired])
                    self.archive.check_input(owner, recovery, req.affinity)
                    validate_import(req.messages, include_last=True)
                    req.import_history = True
                    req.prompt = req.timeout_prompt
                    prev = row = None
                elif rekey:
                    target, restored, _ = rekey
                    # Recheck after hashing and after any pool wait. A match
                    # cannot survive replacement, expiry or another claim.
                    if target != self._rekey_target(owner, req, identity, now):
                        raise Failure(
                            409, "Tool handoff changed. Check the original session."
                        )
                    prev, row = self._find(
                        owner, req, target[0], now, restored, None, None
                    )
                    if not prev:
                        raise Failure(
                            409, "The original tool handoff is no longer live."
                        )
                    # A client alias can be reused by a later call with the
                    # very same prompt. Reserve the public presentation so a
                    # delayed retry cannot deliver the old result there.
                    recovery = digest(
                        ["tool-pair-v1", req.scope_digest, public or prefix]
                    )
                    self.archive.check_input(owner, recovery, prev.affinity)
                    req.echo_prefix = (prefix, public, None)
                else:
                    prev, row = self._find(
                        owner, req, identity, now, prefix, public, latest
                    )
                if (
                    not prev
                    and row is None
                    and not preparing
                    and not req.results
                    and not req.import_history
                ):
                    # Match only blank, opted-in workers. A named blank wins over
                    # a standby regardless of the order of their handshakes.
                    prev = min(
                        (
                            v
                            for v in reversed(self.saved.values())
                            if v.owner == owner
                            and not v.prefix
                            and v.profile == req.profile
                            and v.tokens == req.tokens
                            and v.deadline > now
                            and v.auto_claim
                        ),
                        default=None,
                        key=lambda v: v.standby,
                    )
                delivery = rekey[2] if rekey and not expired else req.live_results
                legacy_pending = getattr(prev, "legacy_pending", None)
                legacy_chat = getattr(req, "legacy_call_id", None)
                if delivery and (legacy_chat or legacy_pending):
                    # A legacy Chat client sees no random tool ID. Resolve a
                    # single handoff only after the ordinary lookup proved
                    # which exact, complete public transcript is being echoed.
                    if (
                        not legacy_chat
                        or not legacy_pending
                        or not prefix
                        or prefix != prev.prefix
                        or prev.owner != owner
                        or prev.login_epoch != self.login_epoch
                        or prev.profile != req.profile
                        or prev.path != req.path
                        or (
                            identity != prev.id
                            and (prev.affinity != req.affinity or prev.legacy_explicit)
                        )
                        or prev.scope_digest != req.scope_digest
                        or len(prev.pending) != 1
                        or delivery.keys() != {legacy_pending}
                    ):
                        raise Failure(
                            409, "No matching pending function in this session"
                        )
                    delivery = {next(iter(prev.pending)): delivery[legacy_pending]}
                if delivery.keys() != (prev.pending.keys() if prev else set()):
                    raise Failure(409, "Missing or mismatched tool results")
                if (
                    delivery
                    and req.references
                    and not (
                        prev.pending_search
                        and req.references.keys() <= prev.pending_search[0]
                    )
                ):
                    raise Failure(
                        409, "Tool reference does not match the pending search"
                    )
                if delivery and req.tokens != prev.tokens:
                    raise Failure(409, "Keep the same token budget for a pending tool")
                if delivery and prev.pending_programs:
                    if req.container_id != prev.pending_container or (
                        req.container_skills is not None
                        and req.container_skills != prev.pending_skills
                    ):
                        raise Failure(409, "Use the original code execution container")
                    if req.prompt or any(
                        part["type"] != "text"
                        for key in prev.pending_programs
                        for part in delivery[key]["content"]
                    ):
                        raise Failure(
                            400, "Programmatic tools require text results only"
                        )
                # Finish a verified in-flight tool handoff even when paused.
                # A new round, prepare, timeout recovery or imported history is
                # not such a handoff, even if the payload contains tool results.
                if (
                    not standby
                    and not delivery
                    and self.dispatch is not None
                    and not self.dispatch.enabled
                ):
                    raise DispatchPaused()
                managed = (
                    not preparing
                    and not standby
                    and self.mode == "live"
                    and self.passive_quota is not None
                    and owner == self.resident
                    and self.pool is not None
                )
                policy = getattr(req, "admission", None) if managed else None
                snapshot = self._capacity() if managed else None
                limit = snapshot["max_turns"] if managed else resident.TURNS
                if (
                    managed
                    and policy is not None
                    and snapshot["plan"]["status"] != "busy"
                ):
                    self.seat_limit = (
                        self.login_epoch,
                        now + 120,
                        admission.new_limit(policy, snapshot),
                    )
                if policy is None:
                    limit = min(limit, resident.TURNS)
                elif not delivery and snapshot["plan"]["status"] == "busy":
                    # Lock contention must not silently replace a measured
                    # usage limit or a more restrictive tier with defaults.
                    raise Failure(
                        429, "Terminal status is being updated. Retry shortly."
                    )
                if not standby:
                    busy = [
                        s.owner
                        for s in [*self.running, *self.saved.values()]
                        if not s.standby and (s.pending or s in self.running)
                    ]
                    if not delivery and (
                        len(busy) >= max(8, limit) or busy.count(owner) >= limit
                    ):
                        raise Failure(
                            429, "No free terminal. Finish or cancel pending calls."
                        )
                if self.pool is None or self.pool.has_room(self.running, prev, limit):
                    if managed:
                        # Charge policy only once there is room to claim. A
                        # draining PID can force this loop to retry admission.
                        error = admission.admit(
                            self,
                            policy,
                            snapshot,
                            continuing=bool((prev and prev.prefix) or row is not None),
                            delivery=bool(delivery),
                            busy=len(busy),
                        )
                        if error is not None:
                            raise Failure(429, error)
                    if delivery and (legacy_pending or rekey):
                        # A capacity wait repeats validation using the public
                        # ID. Replace only after admission, under the same lock.
                        req.results = delivery
                    slot = self._reserve(
                        owner,
                        req,
                        now,
                        prev,
                        row,
                        preparing,
                        standby,
                        prefix,
                        public,
                        latest,
                        expired,
                        recovery,
                        request_id,
                    )
                    if policy is not None:
                        req.turn_limit = limit
                    return slot
                if standby:
                    return None
                # No row or input has been claimed yet. Wait only for a CLI
                # to drain, then repeat all identity, tool and replay checks.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Failure(503, "A previous terminal is still stopping")
                waiting_epoch = self.login_epoch
                self.trim_warm(reserve=1)
            # Periodically recheck even if another waiter consumed the signal.
            self.pool.changed.wait(min(remaining, 0.1))

    def _reserve(
        self,
        owner,
        req,
        now,
        prev,
        row,
        preparing,
        standby,
        prefix,
        public,
        latest,
        expired,
        recovery,
        request_id,
    ):
        # Called with the registry locked, immediately after admission.
        delivery = req.live_results
        if prev:
            slot = self.saved.pop(prev.id)
            slot.response_catalog = None
            if slot.standby:
                slot.name = ""
                slot.reserved = slot.standby = False
        else:
            self._make_room(owner, standby)
            slot = Slot(
                owner,
                archive=self.archive,
                row=row,
                official=self.official,
                quota_cache=self.passive_quota,
            )
            slot.cooling = self.retiring.pop(slot.id, None)
            slot.reserved = preparing
            slot.standby = standby
            slot.login_epoch = self.login_epoch
        slot.started = now
        slot.timing = {}
        slot.history_mode = None
        slot.first_block_kind = None
        slot.pending_echo = None
        slot.pending_client = None
        slot.pending_search = None
        req.refresh_tools = bool(delivery and req.profile != slot.profile)
        search_from = slot.profile if req.refresh_tools else None
        slot.bind_catalog(req)
        if not slot.prefix:
            slot.affinity = req.affinity
        slot.scope_digest = req.scope_digest
        if req.import_history:
            slot.prefix, slot.visible_prefix = prefix, public
        slot.input_digest = (
            input_digest(req, slot.visible_prefix or slot.prefix, latest)
            if latest and slot.prefix
            else recovery
        )
        slot.tokens = req.tokens
        slot.model = req.model
        slot.profile = req.profile
        slot.path = req.path
        slot.warming = preparing
        slot.auto_claim = False
        slot.can_chat = plain_conversation(req.path, req.model, req.profile)
        slot.first_ms = None
        slot.elapsed_ms = None
        slot.meter_usage = {}
        slot.meter_cache = {}
        slot.meter_model = None
        slot.reused = bool(delivery)
        slot.last_request_id = request_id
        if self.archive and not preparing:
            # Durable intent precedes stdin / first tool reply. A crash
            # after this point is never treated as permission to retry.
            try:
                if expired:
                    self.archive.write(slot, "running", timeout_source=expired)
                else:
                    phase = "delivering" if delivery else "running"
                    # Reserve every accepted client presentation against
                    # retries, even when the original response was echoed.
                    alternatives = ()
                    if latest and slot.version:
                        alternatives = tuple(
                            input_digest(req, view, latest)
                            for view in self.archive.echo_inputs(slot.id)
                        )
                    self.archive.write(
                        slot, phase, alternates=alternatives, search_from=search_from
                    )
            except BaseException:
                self._retire(slot)
                raise
        self.running.add(slot)
        if self.pool:
            self.pool.members.add(slot)
            if not standby:
                self.trim_warm()
        return slot

    def keep(self, slot, req, msg=None):
        if msg:
            blocks = msg["content"]
            if req.path != "/v1/messages":
                # A client can only re-submit its own public text and function
                # calls. Hosted tool payloads and hidden IDs remain in the CLI.
                blocks = [v for v in blocks if v["type"] in ("text", "tool_use")]
            if req.chat:
                # Chat's typed SDK parses every nonempty 'content' as JSON.
                # During a structured tool handoff the public reply contains
                # only calls. Hash exactly that externally visible transcript.
                if req.contract and any(b["type"] == "tool_use" for b in blocks):
                    blocks = [b for b in blocks if b["type"] == "tool_use"]
                blocks = sorted(blocks, key=lambda b: b["type"] == "tool_use")
            legacy_pending = None
            if getattr(req, "legacy_call_id", None) and slot.pending:
                calls = [b for b in blocks if b["type"] == "tool_use"]
                if len(calls) != 1 or slot.pending.keys() != {calls[0]["id"]}:
                    raise Failure(502, "Expected one pending legacy function")
                # Hash only the public projection. Do not change the pending
                # bridge, CLI ID, validated arguments, or the outgoing message.
                legacy_pending = req.legacy_call_id
                blocks = [
                    dict(b, id=legacy_pending) if b["type"] == "tool_use" else b
                    for b in blocks
                ]
            history = [req.messages[-1]]
            if blocks and any(v["type"] != "text" or v.get("text") for v in blocks):
                history.append(normalize({"role": "assistant", "content": blocks}))
            else:
                # A refusal, a stop before the first token or a hosted-tool
                # response can lack public text. Keep the explicit continuation ID.
                history.append({"role": "assistant", "content": []})
            previous = req.echo_prefix or (
                slot.prefix,
                slot.visible_prefix,
                slot.latest_signed_prefix,
            )
            # Persist a scoped digest of the input that elicited this
            # batch, before the random tool IDs. A matching earlier batch
            # must still count after timeout or process restart.
            batch = None
            if (
                slot.pending
                and slot.affinity
                and self.archive
                and self.mode == "live"
                and req.path == "/v1/messages"
            ):
                before = history_keys(history[:1], *previous[:2])
                batch = digest(
                    [
                        "handoff-source-v1",
                        slot.affinity,
                        req.scope_digest,
                        before[1] or before[0],
                    ]
                )
                next_prefix, next_public = history_keys(history[1:], *before)
                latest_signed = None
            else:
                next_prefix, next_public, latest_signed = _advance(
                    history,
                    previous,
                    signed=not slot.pending and req.path == "/v1/messages",
                )
            # Keep the v1 archive and raw CLI request unchanged. Only retain
            # digests for a next live tool, never a second copy of the results.
            order = None
            if (
                slot.pending
                and req.live_results
                and self.mode == "live"
                and self.archive
            ):
                prior = getattr(slot, "pending_order", None)
                if prior and req.echo_prefix and req.ordered_prefix not in prior:
                    # A tool-default echo supersedes the previous arguments.
                    prior = None
                ordered = _ordered_results(history[0], req.live_results)
                if prior or ordered:
                    order = _advance(
                        [ordered or history[0], history[1]],
                        prior or previous,
                        signed=any(b["type"] in THOUGHT_BLOCKS for b in blocks),
                    )
            echo = None
            if slot.pending and self.mode == "live" and req.path == "/v1/messages":
                echo = tool_echo(history, req.tools, *previous[:2])
            echoes, handoff = _alma_echoes(req, history, previous, slot.pending)
            search = None
            if slot.pending and req.search_scope and req.path == "/v1/messages":
                ids = frozenset(
                    b["id"]
                    for b in blocks
                    if b["type"] == "tool_use" and b["name"] == "ToolSearch"
                )
                if ids:
                    search = (ids, req.search_scope, req.search_catalog())
        with self.lock:
            if self.closing:
                raise Failure(503, "Stopping")
            if msg:
                if slot.prefix and not slot.reused and not req.import_history:
                    slot.resume_count += 1
                slot.prefix = next_prefix
                if req.chat:
                    slot.legacy_pending = legacy_pending
                if legacy_pending:
                    # Two identical legacy calls have no distinct wire IDs.
                    # Keep the session requirement even after one is consumed,
                    # so a retry cannot silently target its remaining sibling.
                    # Retain only bounded digest and session IDs, never content.
                    recent = getattr(self, "_legacy_recent", {})
                    tag = (slot.owner, slot.profile, slot.affinity, next_prefix)
                    previous = recent.pop(tag, None)
                    slot.legacy_explicit = previous is not None
                    other = self.saved.get(previous)
                    if other and other.prefix == next_prefix:
                        other.legacy_explicit = True
                    recent[tag] = slot.id
                    if len(recent) > MAX_SESSIONS:
                        recent.pop(next(iter(recent)))
                    self._legacy_recent = recent
                slot.visible_prefix = next_public
                slot.latest_signed_prefix = latest_signed
                slot.pending_order = order
                slot.pending_echo = echo
                slot.pending_client = handoff
                slot.pending_search = search
                slot.response_id = req.response_id
                slot.response_catalog = getattr(req, "response_catalog", None)
                slot.turns += 1
                slot.last_use = int(time.time() * 1000)
                if self.archive:
                    unique = self.archive.write(
                        slot,
                        "waiting_tool" if slot.pending else "ready",
                        echoes=echoes,
                        batch=batch,
                    )
                    slot.unique_batch = batch if unique else None
                    if batch and not unique:
                        for other in self.saved.values():
                            if getattr(other, "unique_batch", None) == batch:
                                other.unique_batch = None
            self.running.discard(slot)
            current_epoch = slot.login_epoch == self.login_epoch
            if not current_epoch:
                slot.response_catalog = None
                if slot.standby:
                    # A blank process was still initializing during sign-in.
                    self._retire(slot)
                    self._schedule_standby()
                    return
                self._cool_idle(slot)
            elif slot.discard_cli:
                # A non-tool stop suppressed the CLI's draft. Never feed a
                # subsequent turn into that process or a stale MCP bridge.
                self._cool_idle(slot)
            if slot.standby and self.mode == "live" and slot.discovered_models:
                self.discovered_models = slot.discovered_models
            if self.pool and current_epoch:
                if slot.standby:
                    self.pool.discover(slot.discovered_models)
                elif (
                    msg
                    and slot.turns == 1
                    and not req.import_history
                    and not slot.discard_cli
                ):
                    spare = self.pool.observe(req, self.saved.values())
                    if spare:
                        self._retire(spare)
            slot.warming = False
            slot.deadline = time.monotonic() + (
                self.timeout_tools if slot.pending else 1800
            )
            self.saved[slot.id] = slot
            if getattr(slot, "response_catalog", None):
                _trim_response_catalogs(self.saved)
            self.trim_warm()
            if msg:
                self._schedule_standby()

    @staticmethod
    def receipt(slot, request_id, status):
        # A new turn may claim the worker as soon as keep releases the lock.
        # Freeze this turn before then, without doing meter I/O under the lock.
        slot.elapsed_ms = round((time.monotonic() - slot.started) * 1000, 2)
        return {
            "owner": slot.owner,
            "session": slot.id,
            "model": slot.model,
            "route": slot.path,
            "request_id": request_id,
            "status": status,
            "usage": {
                **slot.meter_usage,
                "cache_creation": getattr(slot, "meter_cache", {}).copy(),
                "reported_model": getattr(slot, "meter_model", None),
            },
            "first_ms": slot.first_ms,
            "elapsed_ms": slot.elapsed_ms,
            "reused": slot.reused,
            "history_mode": slot.history_mode,
            "first_block_kind": slot.first_block_kind,
            "timing": slot.timing.copy(),
        }

    def record(self, slot, request_id, status):
        self.save_receipt(self.receipt(slot, request_id, status))

    def save_receipt(self, receipt):
        try:
            self.meter.record(**receipt)
        except Exception:  # noqa: BLE001 - never repeat inference to repair accounting
            # A statistics failure must never cause a second paid inference.
            with self.lock:
                self.meter_errors += 1

    def prepare_session(self, owner, body, *, standby=False, standby_epoch=None):
        check(
            set(body)
            <= OPTIONS | {"name", "model", "max_tokens", "system", "auto_claim"},
            "Invalid session options",
        )
        check(isinstance(body.get("name", ""), str), "Invalid session name")
        name = body.get("name", "").strip()
        check(
            len(name) <= 48 and all(c.isprintable() for c in name),
            "Invalid session name",
        )
        check(isinstance(body.get("auto_claim", False), bool), "Invalid auto_claim")
        options = {k: v for k, v in body.items() if k not in ("name", "auto_claim")}
        options.setdefault("max_tokens", 4096)
        options.setdefault("model", self.models[0])
        # Build exactly the launch settings of a normal call, without a model turn.
        req = Request(
            options,
            deepseek=bool(self.deepseek_key),
            prepare=True,
            native_cache=self.mode == "live",
        )
        req.path = "/v1/messages"
        req.previous_id = None
        slot = self.claim(
            owner, req, preparing=True, standby=standby, standby_epoch=standby_epoch
        )
        if slot is None:
            return None
        try:
            slot.name = "预热终端 " + slot.id[:6] if standby else name
            slot.auto_claim = body.get("auto_claim", False)
            slot.launch(req, self.base_url, self.timeout_tools, self.deepseek_key)
            self.keep(slot, req)
            return self.describe(slot)
        except BaseException:
            self.drop(slot)
            raise

    def _cool_idle(self, slot):
        # A pending tool must finish on its original process. Its history and
        # session ID stay intact when the process is replaced after the turn.
        if slot.login_epoch != self.login_epoch:
            slot.response_catalog = None
        if not slot.pending:
            if slot.terminal and not slot.cooling:
                slot.cooling = self._reap(slot.end_process)
            slot.login_epoch = self.login_epoch

    def _refresh_signed_in_standby(self):
        """Replace idle native processes on account change, preserving history."""
        self.quota.clear()
        with self.lock:
            if self.closing:
                return
            self.login_epoch += 1
            self.discovered_models = ()
            if self.pool:
                self.pool.reset()
            for slot in list(self.saved.values()):
                if slot.standby and not slot.turns and not slot.pending:
                    self._retire(slot)
                elif self.mode == "live":
                    self._cool_idle(slot)
                else:
                    slot.response_catalog = None
                    slot.login_epoch = self.login_epoch
            self.refresh_after = 0
            self._schedule_standby()

    def catalog(self):
        # No upstream calls, user turns or per-request CLI launches. Keep the
        # compact wire format within the workers' startup health-check budget.
        with self.lock:
            resolved = self.discovered_models
        vendor = "deepseek" if self.deepseek_key else "anthropic"

        def item(model, label):
            return {
                "id": model,
                "object": "model",
                "owned_by": vendor,
                "type": "model",
                "display_name": label,
            }

        rows = [item(model, label) for model, label, _ in resolved]
        targets = {alias: model for model, _, alias in resolved if alias}
        for alias in self.models:
            row = item(alias, alias.title())
            if alias in targets:
                row["resolved_model"] = targets[alias]
            rows.append(row)
        return {
            "object": "list",
            "data": rows,
            "has_more": False,
            "first_id": rows[0]["id"],
            "last_id": rows[-1]["id"],
        }

    def enable_resident(self, owner):
        if self.users != {owner}:
            raise ValueError("A managed VM must have a single owner")
        if self.mode == "live" or (self.mode == "demo" and self.archive):
            self.pool = resident.ResidentPool()
            if self.passive_quota is not None:
                self.pool.resources = resident.resource_limit()
                self.resources_due = time.monotonic() + 5
        self._prepare_standby(owner)
        with self.lock:
            self.resident = owner
            self._schedule_standby()

    def _prepare_standby(self, owner, *, refill=False):
        # The first initialize discovers aliases before serving. Every later
        # claim revalidates demand under the lock, including the login epoch.
        with self.lock:
            epoch = self.login_epoch if refill else None
            preset = (
                self.pool.next_blank(self.saved.values())
                if self.pool
                else resident.Preset(self.models[0])
            )
        if preset:
            self.prepare_session(
                owner, preset.options(), standby=True, standby_epoch=epoch
            )

    def _standby_needed(self):
        target = STANDBY_TARGET
        if self.pool:
            # One discovery handshake per account, even when memory pressure
            # prevents keeping an idle worker. Discard it after initialization.
            target = max(self.pool.blanks, int(self.pool.discovery_needed))
        return (
            self.resident is not None
            and not self.closing
            and self.refresh_after <= time.monotonic()
            and len(self.running) + len(self.saved) < MAX_SESSIONS
            and (not self.pool or not self.running)
            and sum(s.standby for s in (*self.saved.values(), *self.running)) < target
        )

    def _schedule_standby(self):
        # Called under self.lock. Never copy prompts or tools to the next CLI.
        if self._standby_needed() and (self.refill is None or self.refill.done()):
            self.refill = self.reaper.submit(self.refill_terminal)

    def refill_terminal(self):
        # This only performs the CLI initialization handshake. No user messages,
        # model calls, or automatic retries of failed requests are allowed here.
        try:
            for _ in range(resident.TURNS if self.pool else STANDBY_TARGET):
                with self.lock:
                    if not self._standby_needed():
                        return
                self._prepare_standby(self.resident, refill=True)
        except (Failure, OSError, ValueError, StopIteration):
            with self.lock:
                self.refresh_after = time.monotonic() + 60

    def trim_warm(self, *, reserve=0):
        # Run under the gateway lock. A returning session waits for its own
        # retirement only. Slow process shutdown cannot block other requests.
        now = time.monotonic()
        warm = {}
        spares = 0
        if self.pool:
            # Reserve room for every foreground launch before it leaves the
            # lock. Never evict an in-flight process or a pending tool.
            busy = sum(not s.standby for s in self.running)
            busy += sum(bool(s.pending) for s in self.saved.values())
            per_owner = max(0, self.pool.chats - busy - reserve)
        else:
            per_owner = 2
        for s in reversed(list(self.saved.values())):
            if s.pending or not s.terminal or s.cooling:
                continue
            if s.standby:
                if self.pool and spares >= self.pool.blanks:
                    self._retire(s)
                elif s.terminal.process.poll() is None:
                    spares += 1
                    s.warm_until = now + 120
                    s.deadline = now + 1800
                else:
                    # A broken CLI must not trigger an unbounded spawn loop.
                    s.deadline = now
                    self.refresh_after = now + 60
                continue
            count = warm.get(s.owner, 0)
            if (
                s.owner == self.resident
                and count < per_owner
                and (count == 0 or s.prefix)
                and sum(warm.values()) < 4
                and s.deadline > now
                and s.terminal.process.poll() is None
            ):
                # Renew the process without extending a chat's own lease.
                if s.auto_claim and not s.prefix:
                    s.deadline = now + 1800
                s.warm_until = min(now + 120, s.deadline)
            if s.warm_until <= now or count >= per_owner or sum(warm.values()) >= 4:
                if self.archive and s.version:
                    self._retire(s)
                else:
                    s.cooling = self._reap(s.end_process)
            else:
                warm[s.owner] = count + 1

    def drop(self, slot):
        with self.lock:
            self.running.discard(slot)
            self.saved.pop(slot.id, None)
            if self.archive:
                # A failed write leaves a non-idle record. Startup will mark
                # it interrupted before making the history available again.
                with contextlib.suppress(Failure):
                    self.archive.interrupt(slot, slot.interruption)
        slot.close()
        if self.pool:
            self.pool.changed.set()

    def describe(self, s):
        t = s.terminal
        now = time.monotonic()
        live = t is not None and not s.cooling and t.process.poll() is None
        running = s in self.running
        return {
            "id": s.id,
            "name": s.name or ("cc-" + s.id[:8]),
            "model": s.model,
            "max_tokens": s.tokens,
            "pid": t.process.pid if live else None,
            "standby": s.standby,
            "warm": bool(live and not s.pending and s.warm_until > now),
            "state": "starting"
            if s.warming
            else "running"
            if running
            else "waiting_tool"
            if s.pending
            else "idle",
            "created_ms": s.created,
            "last_use_ms": s.last_use,
            "first_ms": s.first_ms,
            "elapsed_ms": s.elapsed_ms,
            "can_chat": s.can_chat,
            "can_resume_probe": bool(
                not running and not s.pending and s.turns and s.can_chat
            ),
            "resume_count": s.resume_count,
            "last_request_id": s.last_request_id,
            "saved": s.phase == "ready",
            "reason": None,
            "turns": s.turns,
            "path": s.path,
            "expires_in": None if running else max(0, round(s.deadline - now)),
        }

    def _rows(self, owner):
        return [
            self.describe(s)
            for s in [*self.running, *self.saved.values()]
            if s.owner == owner
        ]

    def _page(self, owner, live, *, history=False, limit=128, offset=0, search=""):
        needle = search.strip().casefold()
        active = [
            r
            for r in live
            if not (history and r["standby"])
            and (not needle or needle in r["id"] or needle in r["name"].casefold())
        ]
        # At most MAX_SESSIONS live rows can precede an archived row. This
        # gives an exact merged page even for a far offset, with bounded RAM.
        skip = max(0, offset - len(active)) if self.archive else 0
        cold, cold_count = (
            self.archive.cold_page(
                owner,
                [r["id"] for r in live],
                needle,
                skip,
                offset - skip + limit if limit else 0,
            )
            if self.archive
            else ([], 0)
        )
        n = len(active) + cold_count
        data = sorted(
            active + cold, key=lambda r: (r["last_use_ms"], r["id"]), reverse=True
        )
        return {
            "data": data[offset - skip : offset - skip + limit],
            "total": n,
            "has_more": offset + limit < n,
        }

    def page(self, owner, **options):
        with self.lock:
            return self._page(owner, self._rows(owner), **options)

    def sessions(self, owner):
        return self.page(owner)["data"]

    def usage_windows(self, owner):
        """Expose only percentages for the slot owner, never refresh a plan."""
        if self.passive_quota is None or owner != self.resident:
            return {}
        result = {
            "unit": "percent_used",
            "source": "claude-code",
            "platform": "anthropic",
            "five_hour": None,
            "seven_day": None,
        }
        if not self.login.lock.acquire(blocking=False):
            return result
        try:
            if self.login.current is not None or self.login._review:
                return result
            # read() compares local file metadata to invalidate a manual
            # account switch, and checks the individual window expiry times.
            cached = self.passive_quota.read()
        finally:
            self.login.lock.release()
        if cached.get("status") != "ok" or cached.get("stale", True):
            return result
        for name in ("five_hour", "seven_day"):
            window = cached.get(name)
            if window:
                result[name] = {
                    "utilization": window["used_percentage"],
                    "status": None,
                    "resets_at": window.get("resets_at"),
                }
        return result

    def window_reset(self):
        # Keep statistics read-only. Never start a CLI or refresh quota here.
        if self.passive_quota is not None:
            with self.lock:
                quota_view = self._capacity()["quota"]
            if quota_view.get("status") == "ok" and not quota_view.get("stale", True):
                return (quota_view.get("seven_day") or {}).get("resets_at")
        return None

    def overview(self, owner):
        with self.lock:
            live = self._rows(owner)
            listing = self._page(owner, live, history=True, limit=50)
            # Keep active and standby workers visible even with a large archive.
            rows = {s["id"]: s for s in listing["data"]}
            for s in live:
                if s["standby"] or s["pid"] or s["state"] != "idle":
                    rows[s["id"]] = s
            totals = (
                self.archive.counts(owner)
                if self.archive
                else {
                    "interrupted": 0,
                    "saved": 0,
                    "resumed": sum(r["resume_count"] for r in live),
                }
            )
            totals.update(
                total=listing["total"],
                archived=max(
                    0, totals["saved"] - sum(1 for r in live if r["saved"] and r["pid"])
                ),
                waiting_tool=sum(r["state"] == "waiting_tool" for r in live),
                errors=self.archive.errors if self.archive else 0,
                enabled=bool(self.archive),
            )
            result = {"sessions": list(rows.values()), "history": totals}
            if self.dispatch is not None and owner == self.resident:
                result["dispatch"] = self.dispatch.view()
                limit = self.seat_limit
                result["seats"] = {
                    "occupied": sum(
                        1
                        for item in [*self.running, *self.saved.values()]
                        if item.owner == owner
                        and not item.standby
                        and (item.pending or item in self.running)
                    ),
                    "limit": limit[2]
                    if limit
                    and limit[0] == self.login_epoch
                    and limit[1] > time.monotonic()
                    else None,
                }
            if self.pool and owner == self.resident:
                result["process_pool"] = {
                    "standby_target": self.pool.blanks,
                    "standby_ready": sum(s["warm"] and s["standby"] for s in live),
                    "warm_chats": sum(
                        s["warm"] and s["state"] == "idle" and bool(s["turns"])
                        for s in live
                    ),
                    "pressure": self.pool.pressure,
                }
            return result

    def release(self, owner, identity):
        with self.lock:
            if any(s.id == identity and s.owner == owner for s in self.running):
                raise Failure(
                    409,
                    "A request is running. Wait until the current turn is complete.",
                )
            slot = self.saved.get(identity)
            if slot and slot.owner != owner:
                raise Failure(404, "Unknown slot")
            forgotten = bool(self.archive and self.archive.forget(owner, identity))
            if not slot and not forgotten:
                raise Failure(404, "Unknown slot")
            self.saved.pop(identity, None)
            retirement = self.retiring.pop(identity, None)
        if retirement:
            retirement.result()
        if slot:
            slot.close()
            if self.pool:
                self.pool.changed.set()
        if forgotten:
            self.archive.remove_workspace(owner, identity)

    def service_actions(self):
        memory = resident.available_mib() if self.pool else None
        resources = None
        if (
            self.pool
            and self.passive_quota is not None
            and time.monotonic() >= self.resources_due
        ):
            resources = resident.resource_limit()
        with self.lock:
            if self.closing:
                return
            if self.pool:
                if resources is not None:
                    self.pool.resources = resources
                    self.resources_due = time.monotonic() + 5
                self.pool.collect(self.running)
                self.pool.check_memory(
                    memory,
                    sum(s.standby for s in self.saved.values()),
                    sum(
                        not s.standby
                        and s.terminal is not None
                        and (s in self.running or bool(s.pending))
                        for s in self.pool.members
                    ),
                )
            now = time.monotonic()
            self.retiring = {k: v for k, v in self.retiring.items() if not v.done()}
            stale = []
            for s in list(self.saved.values()):
                expired = s.deadline <= now
                broken = (
                    self.archive
                    and s.pending
                    and (not s.terminal or s.terminal.process.poll() is not None)
                )
                if expired or broken:
                    if self.archive:
                        self._retire(
                            s, "tool_timeout" if expired else "tool_interrupted"
                        )
                    else:
                        stale.append(self.saved.pop(s.id))
            self.trim_warm()
            self._schedule_standby()
        for s in stale:
            s.close()

    def _capacity(self):
        """Called with self.lock. Never block on the inverse login lock order."""
        if not self.login.lock.acquire(blocking=False):
            plan, windows = quota.inactive_capacity()
        else:
            try:
                if self.login.current is not None or self.login._review:
                    plan, windows = quota.inactive_capacity()
                else:
                    plan, windows = self.quota.capacity(self.login.plan_epoch)
            finally:
                self.login.lock.release()
        limit = self.pool.max_turns if self.pool else resident.TURNS
        # The Rust policy applies the configured per-plan limits. Without a
        # known class or multiplier, never grant extra foreground processes.
        kind = plan.get("subscription_type")
        if not (
            plan["status"] == "ok"
            and (
                kind == "pro"
                or (kind == "max" and plan.get("rate_limit_tier"))
                or (kind == "team" and plan.get("seat_tier"))
            )
        ):
            limit = min(limit, resident.TURNS)
        return {"plan": plan, "quota": windows, "max_turns": limit}

    def _quota_idle_stamp(self):
        # Use login -> session lock order, and never hold either across a CLI.
        # A reserved blank worker has not accepted a user turn yet.
        with self.login.lock, self.lock:
            if (
                self.closing
                or self.login.current is not None
                or any(not slot.standby for slot in self.running)
                or any(slot.pending for slot in self.saved.values())
            ):
                return None
            self.login.check_ready()
            epoch = self.login_epoch, self.login.plan_epoch
        return epoch, quota.subscription_version(self.login.home)

    def _scheduled_quota(self):
        """Authenticate once locally. Abandon the background read if a turn wins."""
        try:
            stamp = self._quota_idle_stamp()
            if stamp is None:
                return self.quota.read("busy")

            def still_idle():
                return self._quota_idle_stamp() == stamp

            report = self.login._status_report(self.login._proxy(), subscription=True)
            if not still_idle():
                return self.quota.read("busy")
            status = quota.login_status(report)
            if status != "ok":
                return self.quota.clear(status)
            (_, plan_epoch), version = stamp
            if version[-1] is None:
                return self.quota.clear("unavailable")
            if report.get("subscriptionType") is not None:
                # Reuse only fields already present in this authorized status
                # check. Never open another CLI or read a credential for it.
                plan = quota.subscription(
                    report, self.login.home, version, allow_local=False
                )
                self.quota.project(plan_epoch, version, plan, partial=True)
            env = self.login._base_env(self.login._proxy())

            def fetch():
                if not still_idle():
                    return quota._empty("busy")
                return quota.probe(
                    self.official, self.login.home, env, still_idle=still_idle
                )

            return self.quota.refresh(fetch)
        except (OSError, ValueError):
            return self.quota.clear("unavailable")

    def _fetch_quota(self, *, scheduled=False):
        # A nonblocking lease keeps an account switch and a privacy update
        # from racing the read. The inference lock is never held for a probe.
        if not self.control_lock.acquire(blocking=False):
            return self.quota.read("busy")
        try:
            if scheduled:
                return self._scheduled_quota()
            with self.login.lock:
                if self.login.current is not None:
                    return self.quota.read("busy")
                self.login.check_ready()
            # Even during a quota cooldown the terminal may have changed
            # accounts. Verify with the official CLI before using a snapshot.
            status = self.login.status(fresh=True)
            if status.get("statusUnknown"):
                return self.quota.clear("unavailable")
            if not status.get("loggedIn"):
                return self.quota.clear("signed_out")
            env = self.login._base_env(self.login._proxy())
            return self.quota.refresh(
                lambda: quota.probe(self.official, self.login.home, env)
            )
        except Failure:
            return self.quota.clear("unavailable")
        finally:
            self.control_lock.release()

    def _update_privacy(self, data):
        # Login callbacks take login.lock before the session lock too. Don't
        # stop a turn or disconnect a tool in order to apply new settings.
        if not self.control_lock.acquire(blocking=False):
            raise Failure(409, "A slot control operation is in progress")
        try:
            with self.login.lock, self.lock:
                if self.closing:
                    raise Failure(503, "Stopping")
                if (
                    self.login.current is not None
                    or any(not s.standby for s in self.running)
                    or any(s.pending for s in self.saved.values())
                ):
                    raise Failure(409, "Finish the active request, tool or login first")
                saved = privacy.write_policy(data, self.login.home)
                # Blank workers already inside initialize retire on keep().
                # Never discard session history just to replace the CLI.
                self.login_epoch += 1
                if self.pool:
                    self.pool.reset()
                for slot in list(self.saved.values()):
                    if slot.standby:
                        self._retire(slot)
                    else:
                        self._cool_idle(slot)
                self.refresh_after = 0
                self._schedule_standby()
                return saved
        finally:
            self.control_lock.release()

    def admin_request(self, path, raw=None):
        if self.mode != "live" or path not in ADMIN_CONTROLS:
            raise Failure(404, "Control unavailable on this slot")
        if path == "/v1/dispatch":
            if self.dispatch is None:
                raise Failure(404, "Control unavailable on this slot")
            with self.lock:
                if raw is None:
                    return self.dispatch.view()
                try:
                    data = json.loads(
                        raw.decode("utf8"), object_pairs_hook=_unique_object
                    )
                    return self.dispatch.update(data)
                except (ValueError, RecursionError):
                    raise Failure(400, "Invalid dispatch settings") from None
                except LookupError:
                    raise Failure(
                        409, "Dispatch settings changed. Refresh the panel."
                    ) from None
                except sqlite3.Error:
                    raise Failure(503, "Could not save dispatch settings") from None
        if path == "/v1/capacity":
            if self.passive_quota is None:
                raise Failure(404, "Control unavailable on this slot")
            if raw is not None:
                raise Failure(405, "Read-only control")
            with self.lock:
                return self._capacity()
        if path == "/v1/subscription":
            if raw is not None:
                raise Failure(405, "Read-only control")
            plan = self.login.subscription()
            if self.passive_quota is not None and plan["status"] in (
                "signed_out",
                "unsupported",
            ):
                self.quota.clear(plan["status"])
            return plan
        if raw is None:
            if path == "/v1/telemetry":
                return privacy.read_policy(self.login.home)
            return self.quota.read()
        try:
            data = json.loads(
                raw.decode("utf8"),
                object_pairs_hook=_unique_object,
                parse_constant=_invalid_number,
            )
        except (ValueError, RecursionError):
            raise Failure(400, "Invalid control request") from None
        if path == "/v1/telemetry":
            return self._update_privacy(data)
        if (
            self.passive_quota is not None
            and isinstance(data, dict)
            and data.keys() == {"refresh", "scheduled"}
            and data["refresh"] is True
            and data["scheduled"] is True
        ):
            return self._fetch_quota(scheduled=True)
        if (
            not isinstance(data, dict)
            or data.keys() != {"refresh"}
            or data["refresh"] is not True
        ):
            raise Failure(400, "Explicit quota refresh required")
        return self._fetch_quota()

    def login_request(self, path, raw=None):
        """Only a native, single-owner guest may start a login."""
        if self.mode != "live":
            raise Failure(404, "Login is only available on native slots")
        if raw is None:
            state = self.login.state()
            if not state.get("loggedIn") and not state.get("statusUnknown"):
                self.quota.clear()
            return state

        try:
            body = json.loads(
                raw, object_pairs_hook=_unique_object, parse_constant=_invalid_number
            )
        except (ValueError, RecursionError):
            raise Failure(400, "Invalid login request") from None
        check(isinstance(body, dict), "Expected object")
        if path == "/v1/login":
            check(
                set(body) == {"email"}
                or (set(body) == {"email", "browser"} and body["browser"] is True),
                "Provide the account email",
            )
            if not self.control_lock.acquire(blocking=False):
                raise Failure(409, "A slot control operation is in progress")
            try:
                result = self.login.start(body["email"], browser="browser" in body)
                self.quota.clear()
                return result
            finally:
                self.control_lock.release()
        if path == "/v1/login/cancel":
            check(set(body) == {"attempt"}, "Invalid cancellation")
            return self.login.cancel(body["attempt"])
        check(set(body) == {"code", "attempt"}, "Missing login attempt or code")
        return self.login.submit(body["code"], body["attempt"])

    def server_close(self):
        with self.lock:
            self.closing = True
            if self.pool:
                self.pool.changed.set()
            slots = list(self.saved.values()) + list(self.running)
            self.saved.clear()
        for s in slots:
            s.close()
        self.login.close()
        self.reaper.shutdown(wait=True)
        self.deepseek_key = None
        if self.official is not None:
            self.official.close()
        self.meter.close()
        with self.lock:
            if self.archive:
                self.archive.close()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server_version = "Slot/0.1"
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(30)
        self.relay_idle = 0

    def handle_one_request(self):
        # A pooled tunnel can carry unrelated sessions sequentially. No
        # authorization, receipt, adapter or stream state belongs to the socket.
        self.session_id = self.request_id = self.adapter = None
        self.turn_limit = None
        self.history_mode = None
        self.streaming = self.chunked = False
        if self.relay_idle:
            # A negotiated KVM tunnel may idle between requests. As soon as
            # one byte arrives the usual framing and body timeout applies.
            timeout, self.relay_idle = self.relay_idle, 0
            try:
                self.connection.settimeout(timeout)
                if not self.rfile.peek(1):
                    self.close_connection = True
                    return
            except OSError:
                self.close_connection = True
                return
            finally:
                self.connection.settimeout(30)
        # The SDK may reset an idle persistent connection instead of sending
        # EOF. Clear the previous line to distinguish this from a reset while
        # reading headers or handling a request. Keep active errors visible.
        self.raw_requestline = b""
        try:
            super().handle_one_request()
        except ConnectionResetError:
            if self.raw_requestline:
                raise
            self.close_connection = True

    def parse_request(self):
        if not super().parse_request():
            return False
        if self.request_version != "HTTP/1.1":
            self.close_connection = True
        lengths = self.headers.get_all("Content-Length", [])
        if (
            "Transfer-Encoding" in self.headers
            or len(lengths) > 1
            or (lengths and not re.fullmatch(r"[0-9]{1,12}", lengths[0]))
            or (self.command != "POST" and lengths not in ([], ["0"]))
        ):
            self.error(400, "Invalid request framing")
            return False
        return True

    def auth(self):
        keys = self.headers.get_all("x-api-key", [])
        auth = self.headers.get_all("Authorization", [])
        if len(keys) + len(auth) != 1 or (auth and not auth[0].startswith("Bearer ")):
            raise Failure(401, "Use one local API key")
        k = keys[0] if keys else auth[0][7:]
        h = digest(k)
        if h not in self.server.users:
            raise Failure(401, "Invalid gateway key")
        if self.headers.get_all("X-Orbit-Keepalive", []) == ["120"]:
            # Only fixed, authenticated offers. Leave 15 seconds for the
            # controller to discard an idle relay before the guest closes it.
            extended = self.headers.get_all("X-Orbit-Relay-Idle", []) == ["600"]
            self.relay_idle = 615 if extended else 135
        return h

    def end_headers(self):
        if self.relay_idle and not self.close_connection:
            self.send_header("Keep-Alive", f"timeout={self.relay_idle}")
        if self.session_id:
            self.send_header("X-Session-ID", self.session_id)
            if self.history_mode:
                self.send_header("X-Orbit-History", self.history_mode)
        if self.request_id:
            self.send_header("X-Request-ID", self.request_id)
        super().end_headers()

    def send_data(self, p, status=200):
        data = json.dumps(p, ensure_ascii=False).encode()
        self.send_response(status)
        if status == 200 and self.turn_limit is not None:
            self.send_header("X-Orbit-Turn-Limit", str(self.turn_limit))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if status in (409, 410) or (
            status == 403 and (self.request_id or "").startswith("pre_")
        ):
            self.send_header("X-Should-Retry", "false")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def sse(self, name, data):
        if not self.streaming:
            self.send_response(200)
            if self.turn_limit is not None:
                self.send_header("X-Orbit-Turn-Limit", str(self.turn_limit))
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.chunked = self.request_version == "HTTP/1.1"
            if self.chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.streaming = True
        payload = (
            data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        )
        packet = (
            (f"event: {name}\n" if name else "") + "data: " + payload + "\n\n"
        ).encode()
        if self.chunked:
            packet = b"%x\r\n" % len(packet) + packet + b"\r\n"
        self.wfile.write(packet)
        self.wfile.flush()

    def finish_stream(self):
        if self.chunked:
            self.chunked = False
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    def error(self, status, msg, *, preclaim=False, code=None):
        # Authentication, framing or parsing may fail before the complete body
        # is consumed. Never interpret its remaining bytes as another request.
        if (
            not preclaim
            or status not in (409, 410)
            or self.streaming
            or self.headers.get_all("Connection", []) not in ([], ["keep-alive"])
        ):
            self.close_connection = True
        kind = {
            400: "invalid_request_error",
            401: "authentication_error",
            403: "permission_error",
            404: "not_found_error",
            409: "invalid_request_error",
            410: "invalid_request_error",
            429: "rate_limit_error",
        }.get(status, "api_error")
        payload = {
            "type": "error",
            "error": {"type": kind, "message": msg, "code": code or str(status)},
        }
        try:
            if self.streaming:
                if getattr(self, "adapter", None):
                    for name, data in self.adapter.events(payload):
                        self.sse(name, data)
                else:
                    self.sse("error", payload)
                self.finish_stream()
            else:
                self.send_data(payload, status)
        except OSError:
            self.close_connection = True

    def do_GET(self):
        try:
            path = self.path.partition("?")[0]
            if path == "/health":
                return self.send_data({"status": "ok", "mode": self.server.mode})
            owner = self.auth()
            if path in ADMIN_CONTROLS:
                self.check_admin_target(path)
                return self.send_data(self.server.admin_request(path))
            if path == "/v1/login":
                # Whether a login is pending, the URL the owner must open and
                # what the official CLI itself reports for this guest HOME.
                self.check_admin_target(path)
                return self.send_data(self.server.login_request(path))
            if path in ("/v1/usage", "/v1/overview"):
                params = parse_qs(self.path.partition("?")[2])
                try:
                    since = int(params["since_ms"][0]) if "since_ms" in params else None
                    limit = int(params.get("limit", ["50"])[0])
                    if (
                        not 0 <= limit <= 500
                        or since is not None
                        and not 0 <= since <= 2**53
                    ):
                        raise ValueError
                    report = self.server.meter.report(
                        owner,
                        limit=limit,
                        session=params.get("session", [None])[0],
                        since_ms=since,
                        request_id=params.get("request_id", [None])[0],
                        health=path == "/v1/overview",
                        windows=path == "/v1/overview",
                        reset_at=self.server.window_reset()
                        if path == "/v1/overview"
                        else None,
                    )
                    report["record_errors"] = self.server.meter_errors
                    if path == "/v1/overview":
                        report.update(self.server.overview(owner))
                    elif not {"request_id", "session", "since_ms"}.intersection(params):
                        report.update(self.server.usage_windows(owner))
                    return self.send_data(report)
                except (TypeError, ValueError):
                    raise Failure(400, "Invalid usage filter")
            if path in ("/v1/slots", "/v1/sessions"):
                params = parse_qs(self.path.partition("?")[2], keep_blank_values=True)
                if set(params) - {"limit", "offset", "view", "q"} or any(
                    len(v) != 1 for v in params.values()
                ):
                    raise Failure(400, "Invalid session query")
                history = params.get("view", [""])[0]
                query = params.get("q", [""])[0]
                try:
                    limit = int(params.get("limit", ["128"])[0])
                    offset = int(params.get("offset", ["0"])[0])
                except ValueError:
                    raise Failure(400, "Invalid session page")
                if (
                    history not in ("", "history")
                    or not 0 <= limit <= 500
                    or not 0 <= offset <= 2**53
                    or len(query) > 64
                    or not query.isprintable()
                ):
                    raise Failure(400, "Invalid session page")
                return self.send_data(
                    self.server.page(
                        owner,
                        history=bool(history),
                        limit=limit,
                        offset=offset,
                        search=query,
                    )
                )
            if path == "/v1/models":
                return self.send_data(self.server.catalog())
            self.error(404, "Unknown path")
        except Failure as e:
            self.error(e.code, str(e))

    def check_admin_target(self, path):
        if self.path != path or any(
            h in self.headers
            for h in (
                "X-Session-ID",
                "X-Conversation-ID",
                "X-Claude-Code-Session-ID",
                "X-VM2API-Pool",
            )
        ):
            raise Failure(400, "Unexpected control query or session selector")

    def do_DELETE(self):
        try:
            owner = self.auth()
            url = self.path.partition("?")[0]
            if not re.fullmatch(r"/v1/(?:slots|sessions)/[a-f0-9-]{36}", url):
                raise Failure(404, "Unknown slot")
            self.server.release(owner, url.rsplit("/", 1)[-1])
            self.send_data({"released": True})
        except Failure as e:
            self.error(e.code, str(e))

    def do_POST(self):
        received = time.monotonic()
        slot = None
        request_id = "req_" + secrets.token_hex(16)
        recorded = False

        def record_failure(status="error"):
            nonlocal recorded
            if slot and not recorded:
                self.server.record(slot, request_id, status)
                recorded = True

        try:
            owner = self.auth()
            path = self.path.partition("?")[0]
            if path not in ADMIN_CONTROLS and path not in (
                "/v1/messages",
                "/v1/chat/completions",
                "/v1/responses",
                "/v1/sessions",
                "/v1/slots",
                "/v1/login",
                "/v1/login/code",
                "/v1/login/cancel",
            ):
                raise Failure(404, "Unknown path")
            check(
                not self.headers.get("Transfer-Encoding")
                and len(self.headers.get_all("Content-Length", [])) == 1,
                "Single Content-Length required",
            )
            if path in ADMIN_CONTROLS:
                self.check_admin_target(path)
                if path in ("/v1/subscription", "/v1/capacity"):
                    raise Failure(405, "Read-only control")
                size = int(self.headers["Content-Length"])
                if not 0 < size <= 4096:
                    raise Failure(413 if size else 400, "Invalid control request size")
                raw = self.rfile.read(size)
                if len(raw) != size:
                    raise Failure(400, "Incomplete control request")
                return self.send_data(self.server.admin_request(path, raw))
            if path in ("/v1/login", "/v1/login/code", "/v1/login/cancel"):
                # A login is never an inference request: no selector, no slot,
                # no prewarmed terminal and no metering.
                self.check_admin_target(path)
                size = int(self.headers.get("Content-Length", "0"))
                check(size > 0, "Missing login request")
                if size > (32768 if path == "/v1/login/code" else 4096):
                    raise Failure(413, "Login request too large")
                raw = self.rfile.read(size)
                return self.send_data(self.server.login_request(path, raw))
            if self.server.mode == "live":
                self.server.login.check_ready()
            identity, affinity = selectors(self.headers, owner)
            size = int(self.headers.get("Content-Length", "0"))
            limit = 4 if path in ("/v1/sessions", "/v1/slots") else 32
            if size > limit * 1024 * 1024:
                raise Failure(413, f"Request exceeds {limit} MiB")
            check(size > 0, "Missing body")
            body = self.rfile.read(size)
            check(len(body) == size, "Incomplete request")
            body = json.loads(body, parse_constant=_invalid_number)
            check(isinstance(body, dict), "Expected object")
            if path in ("/v1/sessions", "/v1/slots"):
                check(not affinity, "A conversation label is only valid for inference")
                return self.send_data(self.server.prepare_session(owner, body), 201)
            previous_id = (
                body.pop("previous_response_id", None)
                if path == "/v1/responses"
                else None
            )
            if previous_id is not None:
                check(
                    isinstance(previous_id, str) and previous_id.startswith("resp_"),
                    "Invalid previous_response_id",
                )
            inherited = None
            # Only an omitted/null catalog inherits. An explicit [] must
            # never silently re-enable tools. Selectors are per generation.
            if previous_id and body.get("tools") is None and identity is None:
                inherited = self.server.response_catalog(
                    owner, affinity, previous_id, body.get("metadata")
                )
                if inherited:
                    if size + len(inherited) > limit * 1024 * 1024:
                        raise Failure(
                            413, "Request exceeds the inherited context limit"
                        )
                    body["tools"] = json.loads(inherited)
            # The managed API follows the public gateway's Responses shape.
            # Still expose an implicitly inherited catalog so a delta caller
            # can tell which tools are in scope. This never affects admission.
            adapter = None
            if path != "/v1/messages":
                compact = (
                    path == "/v1/responses"
                    and inherited is None
                    and self.headers.get_all("X-Orbit-Responses", []) == ["vm2api"]
                )
                adapter = Adapter(path, body, echo_catalog=not compact)
            self.adapter = adapter
            known_launch = None
            messages = body.get("messages")
            if (
                identity
                and not adapter
                and isinstance(messages, list)
                and any(
                    isinstance(m, dict) and m.get("role") == "system" for m in messages
                )
            ):
                known_launch = self.server.known_launch(owner, identity)
            req = Request(
                adapter.body if adapter else body,
                deepseek=bool(self.server.deepseek_key),
                declared_tools=adapter.declared_tools if adapter else None,
                native_cache=self.server.mode == "live",
                per_turn_system=adapter is not None,
                allow_interleaved_results=True,
                known_launch=known_launch,
            )
            if adapter:
                adapter.model = req.model
                req.legacy_call_id = adapter.legacy_call_id
            req.chat = path == "/v1/chat/completions"
            req.previous_id = previous_id
            req.response_id = adapter.id if path == "/v1/responses" else None
            req.path = path
            req.affinity = affinity
            if req.response_id:
                req.inherited_catalog = inherited is not None
                req.response_catalog = inherited or _response_catalog(body.get("tools"))
            if self.server.passive_quota is not None and owner == self.server.resident:
                try:
                    req.admission = admission.parse(
                        self.headers.get_all("X-Orbit-Admission", [])
                    )
                except ValueError:
                    raise Failure(400, "Invalid admission policy") from None

            held = []

            def emit(evt, *, committed=False):
                # Tool arguments are actionable. Publish only after the entire
                # pending handoff and its receipt have been recorded.
                if not committed and (current.pending or req.contract):
                    if req.stream:
                        held.append(evt)
                    return
                # A committed stream can be draining concurrently with the
                # next turn on this slot. Never overwrite that turn's timer.
                if (
                    not committed
                    and current.first_ms is None
                    and (
                        (
                            evt["type"] == "content_block_delta"
                            and evt["delta"].get("text")
                        )
                        or (
                            evt["type"] == "content_block_start"
                            and evt["content_block"]["type"] == "text"
                            and evt["content_block"].get("text")
                        )
                    )
                ):
                    current.first_ms = round(
                        (time.monotonic() - current.started) * 1000, 2
                    )
                if not req.stream:
                    return
                if adapter:
                    for name, data in adapter.events(evt):
                        self.sse(name, data)
                else:
                    self.sse(evt["type"], evt)

            try:
                slot = current = self.server.claim(
                    owner, req, identity, request_id=request_id
                )
            except Failure as conflict:
                paused = isinstance(conflict, DispatchPaused)
                if not paused and conflict.code not in (409, 410):
                    raise
                # The authenticated, framed input was consumed completely.
                # No model turn was dispatched. Use a diagnostic namespace
                # distinct from req_ so no usage receipt lookup is scheduled.
                self.request_id = "pre_" + request_id.removeprefix("req_")
                self.error(
                    conflict.code,
                    str(conflict),
                    preclaim=True,
                    code="terminal_dispatch_paused" if paused else None,
                )
                return
            slot.timing["intake_ms"] = round((slot.started - received) * 1000, 2)
            self.turn_limit = getattr(req, "turn_limit", None)
            self.session_id = slot.id
            self.request_id = request_id
            if not req.live_results:
                slot.launch(
                    req,
                    self.server.base_url,
                    self.server.timeout_tools,
                    self.server.deepseek_key,
                )
            if req.live_results:
                self.history_mode = "tool"
            elif req.import_history:
                self.history_mode = "imported"
            elif slot.reused:
                self.history_mode = "warm"
            elif slot.resuming:
                self.history_mode = "resumed"
            else:
                self.history_mode = "new"
            slot.history_mode = self.history_mode
            msg = slot.turn(req, emit)
            receipt = self.server.receipt(
                slot, request_id, "tool" if slot.pending else "ok"
            )
            self.server.keep(slot, req, msg)
            # A broken client after a complete response cannot revoke a new turn.
            slot = None
            self.server.save_receipt(receipt)
            if req.stream:
                for event in held:
                    emit(event, committed=True)
                emit(
                    {
                        "type": "message_delta",
                        "delta": {
                            **{
                                k: msg[k]
                                for k in ("container", "stop_details")
                                if k in msg
                            },
                            "stop_reason": msg["stop_reason"],
                            "stop_sequence": msg["stop_sequence"],
                        },
                        **{
                            k: msg[k]
                            for k in ("context_management", "diagnostics")
                            if k in msg
                        },
                        "usage": msg["usage"],
                    },
                    committed=True,
                )
                emit({"type": "message_stop"}, committed=True)
                self.finish_stream()
            else:
                self.send_data(adapter.response(msg) if adapter else msg)
        except Failure as e:
            record_failure()
            self.error(e.code, str(e))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            record_failure("cancelled")
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
            RecursionError,
        ) as e:
            record_failure()
            if slot is None:
                self.error(
                    400, str(e)[:180] if type(e) is ValueError else "Malformed request"
                )
            else:
                self.error(502, "Unexpected CLI or adapter response")
        except Exception as e:  # noqa: BLE001 - keep private CLI errors out of HTTP replies
            record_failure()
            self.error(500, "Gateway failure: " + type(e).__name__)
        finally:
            if slot:
                record_failure()
                self.server.drop(slot)


def valid_key(key):
    return isinstance(key, str) and re.fullmatch(r"[!-~]{12,512}", key) is not None


def start_gateway(
    users,
    *,
    base_url=None,
    port=8787,
    tool_timeout=120,
    deepseek_key=None,
    meter_path=None,
    history_dir=None,
    official=None,
    expected_proxy=UNMANAGED,
):
    server = Gateway(
        users,
        base_url,
        port,
        tool_timeout,
        deepseek_key,
        meter_path,
        history_dir,
        official=official,
        expected_proxy=expected_proxy,
    )
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True
    ).start()
    return server


def local_key(folder):
    # Local HTTP access only. Never read a Claude profile or pass this to the CLI.
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    state = folder.lstat()
    if (
        not stat.S_ISDIR(state.st_mode)
        or state.st_uid != os.getuid()
        or state.st_mode & 0o077
    ):
        raise SystemExit("本机接口密钥目录必须是当前用户私有目录。")
    target = folder / "client-key"
    try:
        fd = os.open(
            target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
    except FileExistsError:
        st = target.lstat()
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_mode & 0o077
        ):
            raise SystemExit("本机接口密钥文件权限异常。")
        with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW)) as stream:
            k = stream.read(256).strip()
        if not re.fullmatch(r"slot-[a-zA-Z0-9_-]{43}", k):
            raise SystemExit("本机接口密钥文件格式异常。")
        return k
    with os.fdopen(fd, "w") as stream:
        k = "slot-" + secrets.token_urlsafe(32)
        stream.write(k + "\n")
    return k


def main(*, managed_listener=None):
    # The resident process, auth subprocesses and a separately attached PTY
    # must all see the same working endpoint until the gateway has stopped.
    with contextlib.ExitStack() as lifetime:
        return _main(lifetime, managed_listener)


def _main(lifetime, managed_listener):
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--demo", action="store_true", help="real CLI with a local simulated provider"
    )
    mode.add_argument(
        "--native",
        action="store_true",
        help="let the current official CLI handle authentication",
    )
    mode.add_argument(
        "--deepseek", action="store_true", help="official CLI with DeepSeek Flash"
    )
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--pinned", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--keep-client-key",
        action="store_true",
        help="keep only the local gateway key between VM restarts",
    )
    args = parser.parse_args()
    official = None
    if args.managed or args.pinned:
        official = OfficialCLI()
        try:
            official.check()
        except IntegrityError as exc:
            print("@slot:integrity-failed", flush=True)
            parser.error(str(exc))
        if args.managed:
            if managed_listener is not None:
                # Docker runs the managed guest directly, with no Lima preamble.
                print(f"{CLI_VERSION} (Claude Code)", flush=True)
            print("@slot:verified " + CLI_SHA, flush=True)
    elif not shutil.which("claude"):
        parser.error("未找到官方 claude 命令。")
    if not 0 <= args.port <= 65535:
        parser.error("Invalid port")
    mock = None
    base_url = None
    upstream_key = None
    run_check = False
    os.umask(0o077)
    client_key = None
    if args.managed:
        if sys.stdin.isatty():
            parser.error("需要专用管理管道。")
        print("@slot:config", flush=True)
        try:
            config = json.loads(sys.stdin.readline(8192))
            client_key = config["client_key"]
            if not isinstance(client_key, str) or not re.fullmatch(
                r"slot-[A-Za-z0-9_-]{43}", client_key
            ):
                raise ValueError
            if args.deepseek:
                upstream_key = config["upstream_key"]
                if not valid_key(upstream_key):
                    raise ValueError
            proxy_url = config.get("proxy_url")
            if proxy_url is not None and not valid_proxy(proxy_url):
                raise ValueError
            if args.native:
                proxy_url = lifetime.enter_context(cli_proxy(proxy_url))
            if proxy_url is None:
                clear_proxy()
            else:
                write_proxy(proxy_url)
            del config
        except (ValueError, KeyError, TypeError):
            parser.error("槽位启动配置无效。")
    if args.deepseek:
        if not args.managed:
            upstream_key = os.environ.pop("DEEPSEEK_API_KEY", None)
        if upstream_key is None:
            if not sys.stdin.isatty():
                parser.error("请在本机交互终端内启动，以隐藏输入 DeepSeek Key。")
            print("原版 Claude Code  →  DeepSeek Flash  ·  仅本机")
            try:
                upstream_key = getpass.getpass(
                    "粘贴 DeepSeek API Key（输入隐藏，回车确认） "
                ).strip()
            except (KeyboardInterrupt, EOFError):
                return
            if valid_key(upstream_key):
                try:
                    run_check = input(
                        "运行续聊和工具自检？向本机发送三次请求，会消耗 DeepSeek 额度 [y/N] "
                    ).strip().lower() in ("y", "yes")
                except (KeyboardInterrupt, EOFError):
                    return
        if not valid_key(upstream_key):
            parser.error("DeepSeek Key 为空或格式无效。")
    if args.demo:
        from mock_model import start_mock

        mock = start_mock(simulate_cache=args.managed)
        base_url = f"http://127.0.0.1:{mock.server_port}"
        keys = ["demo-local-a", "demo-local-b"]
    else:
        keys = [
            local_key(
                Path.home()
                / ".local"
                / "state"
                / ("slot-deepseek" if args.deepseek else "slot-gateway")
            )
            if args.keep_client_key
            else "slot-" + secrets.token_urlsafe(32)
        ]
    if client_key:
        keys = [client_key]
    meter_path = None
    if args.managed or args.keep_client_key:
        mode_id = "demo" if args.demo else "deepseek" if args.deepseek else "native"
        meter_path = (
            Path.home() / ".local" / "state" / "slot-usage" / (mode_id + ".sqlite3")
        )
    try:
        g = start_gateway(
            keys,
            base_url=base_url,
            port=args.port,
            deepseek_key=upstream_key,
            meter_path=meter_path,
            history_dir=(Path.home() / ".local" / "state" / "slot-history")
            if args.managed
            else None,
            official=official,
            expected_proxy=proxy_url if args.managed else UNMANAGED,
        )
    except OSError:
        if mock:
            mock.shutdown()
            mock.server_close()
        parser.error("本地端口不可用。")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: stop.set())
    try:
        if args.managed:

            def watch_parent():
                try:
                    sys.stdin.readline()
                finally:
                    stop.set()

            threading.Thread(target=watch_parent, daemon=True).start()
            g.enable_resident(digest(keys[0]))
            from attach import share_local_access

            with (
                share_local_access(keys[0], g.server_port, native=args.native),
                managed_listener(g) if managed_listener else contextlib.nullcontext(),
            ):
                if g.dispatch is not None:
                    # Report the initial switch over the already verified
                    # control pipe. Listing the fleet needs no extra guest RPC.
                    with g.lock:
                        print(
                            "@slot:dispatch " + json.dumps(g.dispatch.view()),
                            flush=True,
                        )
                print("@slot:ready", flush=True)
                stop.wait()
            return
        else:
            print(
                "本机演示 · 上游回显"
                if mock
                else "DeepSeek Flash · 经原版 Claude Code 调用，使用 DeepSeek 额度"
                if args.deepseek
                else "本机自用 · 直接启动当前用户的原版 CLI，调用会使用你的额度"
            )
            print(f"OpenAI Base URL   http://127.0.0.1:{g.server_port}/v1")
            print(f"Anthropic Base URL   http://127.0.0.1:{g.server_port}")
            print("本地 API Key   " + keys[0])
            print(f"模型   {g.models[0]}     按 Ctrl+C 停止。", flush=True)
        if run_check:
            from deepseek_check import run

            run(g.server_port, keys[0])
        stop.wait()
    finally:
        g.shutdown()
        g.server_close()
        if mock:
            mock.shutdown()
            mock.server_close()


if __name__ == "__main__":
    main()
