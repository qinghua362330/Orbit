"""Local gateway. In native mode only the official CLI deals with upstream authentication."""

import argparse
import contextlib
import getpass
import json
import os
import re
import secrets
import shutil
import signal
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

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
    MODELS,
    THOUGHT_BLOCKS,
    Request,
    alma_context,
    check,
    digest,
    normalize,
    plain_conversation,
    validate_import,
)
from turn_options import OPTIONS

MAX_SESSIONS = 128
ADMIN_CONTROLS = frozenset({"/v1/telemetry", "/v1/quota", "/v1/subscription"})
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
        previous = digest([previous, m])
    return previous


def history_keys(messages, previous="", public=None):
    """Keep the v1 digest and, only when needed, a visible-only alternative."""
    exact = history_key(messages, previous)
    if public or any(
        b["type"] in THOUGHT_BLOCKS for m in messages for b in m["content"]
    ):
        return exact, history_key(messages, public or previous, visible=True)
    return exact, None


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


def matches_search_expansion(slot, owner, req, prefix, *, explicit=False):
    """Accept only newly discovered definitions from this exact live handoff."""
    if not (
        slot.pending_search
        and req.references
        and req.path == slot.path == "/v1/messages"
        and slot.owner == owner
        and slot.phase == "waiting_tool"
        and (slot.affinity == req.affinity or (explicit and not req.affinity))
        and slot.pending.keys() == req.results.keys()
        and (prefix or explicit)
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
        self.models = (DEEPSEEK_MODEL,) if deepseek_key else MODELS
        self.discovered_models = ()
        self.reaper = ThreadPoolExecutor(max_workers=2, thread_name_prefix="slot-close")
        self.timeout_tools = tool_timeout
        self.lock = threading.Lock()
        self.saved = {}
        self.running = set()
        self.archive = None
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
        if not identity and (req.previous_id or prefix):
            if self.archive:
                if latest and prefix:
                    self.archive.check_input(
                        owner, input_digest(req, public or prefix, latest), req.affinity
                    )
                identity = self.archive.seek(owner, req, prefix)
                if not identity and req.tool_echo:
                    matches = [
                        s.id
                        for s in self.saved.values()
                        if matches_tool_echo(s, owner, req)
                        or matches_tool_echo(s, owner, req, client=True)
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
                    if matches_search_expansion(s, owner, req, prefix)
                ]
                if len(matches) == 1:
                    identity = matches[0]
            if not identity:
                if (
                    self.mode == "live"
                    and self.archive
                    and req.path == "/v1/messages"
                    and not req.previous_id
                    and not req.results
                ):
                    self.archive.check_import(owner, req, prefix, public or prefix)
                    validate_import(req.messages)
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
        # The CLI receives only the newest input. A matching ID alone must
        # never import missing messages, change tools or switch protocols.
        expanded = head and (profile != req.profile or path != req.path)
        if expanded:
            if not prev or not matches_search_expansion(
                prev, owner, req, prefix, explicit=explicit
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
            elif prev and (expanded or matches_tool_echo(prev, owner, req)):
                # Only a verified schema default can amend a native handoff.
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
        if (
            req.results
            and prefix
            and self.mode == "live"
            and self.archive
            and req.path == "/v1/messages"
        ):
            req.tool_echo = tool_echo(req.messages[:-1], req.tools)
            if not req.tool_echo and public:
                # A signed reply can match the mixed digest without adding defaults.
                req.tool_echo = ((prefix,), set())
        latest = None
        if (
            self.mode == "live"
            and self.archive
            and req.path == "/v1/messages"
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
                delivery = req.live_results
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
                if not delivery and not standby:
                    busy = [
                        s.owner
                        for s in [*self.running, *self.saved.values()]
                        if not s.standby and (s.pending or s in self.running)
                    ]
                    if len(busy) >= 8 or busy.count(owner) >= resident.TURNS:
                        raise Failure(
                            429, "No free terminal. Finish or cancel pending calls."
                        )
                if self.pool is None or self.pool.has_room(self.running, prev):
                    return self._reserve(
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
            next_prefix, next_public, latest_signed = _advance(
                history,
                previous,
                signed=not slot.pending and req.path == "/v1/messages",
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
                slot.visible_prefix = next_public
                slot.latest_signed_prefix = latest_signed
                slot.pending_echo = echo
                slot.pending_client = handoff
                slot.pending_search = search
                slot.response_id = req.response_id
                slot.turns += 1
                slot.last_use = int(time.time() * 1000)
                if self.archive:
                    self.archive.write(
                        slot, "waiting_tool" if slot.pending else "ready", echoes=echoes
                    )
            self.running.discard(slot)
            current_epoch = slot.login_epoch == self.login_epoch
            if not current_epoch:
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
            "usage": slot.meter_usage.copy(),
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
        with self.lock:
            if self.closing:
                return
            if self.pool:
                self.pool.collect(self.running)
                self.pool.check_memory(
                    memory, sum(s.standby for s in self.saved.values())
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
            epoch = self.login_epoch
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
            _, version = stamp
            if version[-1] is None:
                return self.quota.clear("unavailable")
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
        super().handle_one_request()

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
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if status in (409, 410):
            self.send_header("X-Should-Retry", "false")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def sse(self, name, data):
        if not self.streaming:
            self.send_response(200)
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

    def error(self, status, msg, *, preclaim=False):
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
            404: "not_found_error",
            409: "invalid_request_error",
            410: "invalid_request_error",
            429: "rate_limit_error",
        }.get(status, "api_error")
        payload = {
            "type": "error",
            "error": {"type": kind, "message": msg, "code": str(status)},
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
                    )
                    report["record_errors"] = self.server.meter_errors
                    if path == "/v1/overview":
                        report.update(self.server.overview(owner))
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
            for h in ("X-Session-ID", "X-Conversation-ID", "X-Claude-Code-Session-ID")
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
                if path == "/v1/subscription":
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
            adapter = Adapter(path, body) if path != "/v1/messages" else None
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
            req.chat = path == "/v1/chat/completions"
            req.previous_id = previous_id
            req.response_id = adapter.id if path == "/v1/responses" else None
            req.path = path
            req.affinity = affinity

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
                if conflict.code not in (409, 410):
                    raise
                # The authenticated, framed input was consumed completely.
                # No model turn was dispatched. Use a diagnostic namespace
                # distinct from req_ so no usage receipt lookup is scheduled.
                self.request_id = "pre_" + request_id.removeprefix("req_")
                self.error(conflict.code, str(conflict), preclaim=True)
                return
            slot.timing["intake_ms"] = round((slot.started - received) * 1000, 2)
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
