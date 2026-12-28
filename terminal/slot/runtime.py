"""Run the original CLI under a PTY, using its machine-readable event stream."""

import contextlib
import io
import json
import os
import re
import secrets
import selectors
import shutil
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from bridge import publish
from official import CLI_PATH, IntegrityError
from proxyenv import apply as apply_proxy
from schema import (
    ASSISTANT_DATA,
    DEEPSEEK_MODEL,
    THOUGHT_BLOCKS,
    bridge_content,
    json_chunks,
)
from turn_options import (
    PREFIX,
    bridge_name,
    caller_version,
    encode,
    tool_caller,
    valid_builtin_arguments,
)

import contracts
import privacy
from terminal import Terminal

HERE = Path(__file__).resolve().parent
DEEPSEEK_URL = "https://api.deepseek.com/anthropic"
TURN_IDLE_SECONDS = 180
TURN_MAX_SECONDS = 900
# A single Linux execve environment item has a kernel size limit. Send larger
# validated catalogs via the same acknowledged control channel as later turns.
MAX_LAUNCH_EXTRA = 96 * 1024
_MESSAGE_FIELDS = ("container", "diagnostics", "context_management", "stop_details")
_USAGE_DETAILS = (
    "server_tool_use",
    "cache_creation",
    "output_tokens_details",
    "inference_geo",
    "speed",
    "service_tier",
    "iterations",
)


def _public_fields(obj, keys):
    return {k: obj[k] for k in keys if obj.get(k) is not None}


_CLI_MODEL_IDS = {
    "claude-fable-5.1": "claude-fable-5-1",
    "claude-opus-5.5": "claude-opus-5-5",
    "claude-opus-5.6": "claude-opus-5-6",
    "claude-sonnet-5.6": "claude-sonnet-5-6",
}


def cli_model_id(model):
    """Mirror vm2_sched_helpers::DOTTED_IDS only at the CLI launch boundary.

    Keep the exact caller spelling for key authorization and session affinity.
    Do not guess at future, dated or user-defined model identifiers.
    """
    base = model.removesuffix("[1m]")
    return _CLI_MODEL_IDS.get(base, base) + model[len(base) :]


def cli_models(response):
    """Keep model IDs only. The initialize reply can also contain account data."""
    entries = response.get("models") if isinstance(response, dict) else None
    if not isinstance(entries, list):
        return ()
    result = {}
    for entry in entries[:128]:
        if not isinstance(entry, dict):
            continue
        # Context modifiers are CLI options, not distinct model detail URLs.
        for raw in (entry.get("resolvedModel"), entry.get("value")):
            if not isinstance(raw, str):
                continue
            model = re.sub(r"\[1[mM]\]$", "", raw)
            match = re.fullmatch(
                r"claude-([a-z]{2,24})-([0-9]{1,2}(?:[.-][0-9]{1,2})?)(?:-[0-9]{8})?",
                model,
            )
            if match:
                break
        else:
            continue
        family, version = match.groups()
        label = f"{family.title()} {version.replace('-', '.')}"
        # "default" and the explicit family can share a resolved ID.
        value = entry.get("value")
        alias = family if value in (family, family + "[1m]", family + "[1M]") else None
        if model in result or len(result) < 24:
            result[model] = (label, alias or result.get(model, (None, None))[1])
    return tuple((key, *info) for key, info in result.items())


def _reject_constant(_):
    raise ValueError("Invalid JSON number")


class Failure(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def upstream(msg):
    return Failure(502, msg)


def _same_arguments(left, right):
    # JSON booleans and numbers are distinct. The CLI may re-encode 1.0 as 1.
    if left is right:
        return True
    if type(left) is not type(right):
        return (
            type(left) in (int, float) and type(right) in (int, float) and left == right
        )
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _same_arguments(left[k], right[k]) for k in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _same_arguments(a, b) for a, b in zip(left, right)
        )
    return left == right


def _tool_input(block, args):
    if args:
        try:
            block["input"] = json.loads(args, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            raise upstream("Invalid tool input JSON") from None
    if not isinstance(block["input"], dict):
        raise upstream("Tool input must be a JSON object")


def remaining(deadline):
    n = deadline - time.monotonic()
    if n <= 0:
        raise Failure(504, "CLI response timed out")
    return n


def seed_transcript(folder, messages, tools):
    """Create a short-lived, role-preserving input for CLI --fork-session.

    Never reuse a client path, transcript envelope, session ID or CLI setting.
    Validated, completed tool calls are historical data, never bridge events.
    """
    source = str(uuid.uuid4())
    path = folder / (source + ".jsonl")
    parent = None
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        for message in messages:
            content = []
            for block in message["content"]:
                kind = block["type"]
                if kind in THOUGHT_BLOCKS:
                    continue
                if kind == "tool_use":
                    block = {**block, "name": PREFIX + bridge_name(block["name"])}
                elif kind == "tool_result":
                    block = {
                        **block,
                        "content": bridge_content(block["content"], tools),
                    }
                content.append(block)
            row = {
                "type": message["role"],
                "parentUuid": parent,
                "uuid": str(uuid.uuid4()),
                "sessionId": source,
                "message": {"role": message["role"], "content": content},
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "isSidechain": False,
            }
            for chunk in json_chunks(row):
                stream.write(chunk)
            stream.write(b"\n")
            parent = row["uuid"]
    return path


def _meter_cache(usage):
    """Only the two documented numeric counters may enter a private receipt."""
    cache = usage.get("cache_creation")
    if not isinstance(cache, dict):
        return {}
    return {
        key: cache[key]
        for key in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
        if type(cache.get(key)) is int and 0 <= cache[key] < 2**63
    }


class Slot:
    def __init__(
        self, owner, *, archive=None, row=None, official=None, quota_cache=None
    ):
        self.owner = owner
        self.official = official
        self.quota_cache = quota_cache
        self.tmp = tempfile.TemporaryDirectory(prefix="local-slot-")
        self.scratch = self.root = Path(self.tmp.name)
        self.archive = archive
        self.version = 0
        self.phase = "new"
        self.resume_count = 0
        self.last_request_id = None
        self.resuming = False
        self.interruption = None
        self.id = str(uuid.uuid4())
        self.terminal = None
        self.cli_idle = False
        self.discard_cli = False
        self.discovered_models = ()
        self.pending = {}
        self.waiting_result = None
        self.pending_echo = None
        self.pending_client = None
        self.pending_search = None
        self.pending_programs = {}
        self.pending_container = None
        self.pending_skills = None
        self.loaded_tools = set()
        self.loaded_mask = None
        self.deadline = 0
        self.lock = threading.Lock()
        self.closed = False
        self.prefix = ""
        self.visible_prefix = None
        self.latest_signed_prefix = None
        self.input_digest = None
        self.scope_digest = None
        self.seed = None
        self.affinity = None
        self.warm_until = 0
        self.process_tokens = None
        self.cooling = None
        self.process_profile = None
        self.process_privacy = None
        self.process_extra = ""
        self.process_short_cache = False
        self.legacy_cache = False
        self.config_request = None
        self.name = ""
        self.response_id = None
        self.response_catalog = None
        self.unique_batch = None
        self.turns = 0
        self.first_ms = None
        self.elapsed_ms = None
        self.started = time.monotonic()
        self.timing = {}
        self.first_block_kind = None
        self.history_mode = None
        self.created = int(time.time() * 1000)
        self.last_use = self.created
        self.profile = None
        self.path = None
        self.can_chat = False
        self.warming = False
        self.standby = False
        self.reserved = False
        self.auto_claim = False
        self.reused = False
        self.meter_usage = {}
        self.meter_cache = {}
        self.meter_model = None
        if archive is not None:
            try:
                if row is not None:
                    archive.restore(self, row)
                else:
                    self.root = archive.new_workspace(owner, self.id)
            except BaseException:
                self.tmp.cleanup()
                raise

    @property
    def privacy_revision(self):
        return self.process_privacy["revision"] if self.process_privacy else None

    def mark(self, stage):
        # One monotonic origin per HTTP turn. These are observed offsets,
        # not estimates of time spent inside the remote model.
        if stage not in self.timing:
            self.timing[stage] = round((time.monotonic() - self.started) * 1000, 2)

    def launch(self, req, base_url, timeout, deepseek_key=None):
        self.resuming = False
        if self.cooling:
            self.cooling.result()
            self.cooling = None
        # Use a single snapshot for reuse and launch. A changed policy applies
        # on the next user turn, never mid-delivery of a pending tool result.
        policy = None if base_url or deepseek_key else privacy.launch_policy()
        if self.terminal:
            if (
                not self.discard_cli
                and self.terminal.process.poll() is None
                and req.tokens == self.process_tokens
                and req.profile == self.process_profile
                and policy == self.process_privacy
                and time.monotonic() < self.warm_until
            ):
                self.reused = True
                self.cli_idle = False
                self.configure_turn(req)
                self.feed(self.terminal.process, req.prompt)
                return
            self.end_process()
        self.resuming = bool(self.prefix) and not req.import_history
        if self.resuming and self.archive:
            try:
                self.archive.verify_workspace(self.owner, self.id)
            except Failure:
                self.interruption = "history_unavailable"
                raise
        cli = str(CLI_PATH) if self.official is not None else shutil.which("claude")
        if not cli:
            raise Failure(503, "claude not found on PATH")
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root) if base_url or deepseek_key else os.environ["HOME"],
            "TMPDIR": str(self.scratch),
            "XDG_CACHE_HOME": str(self.scratch / "cache"),
            "TERM": "xterm-256color",
            "DISABLE_AUTOUPDATER": "1",
            "ENABLE_TOOL_SEARCH": "false",
            "LANG": "en_US.UTF-8",
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(req.tokens),
        }
        if policy is not None:
            env = privacy.apply_policy(env, policy)
        else:
            env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
            if self.archive and not self.resuming:
                (self.root / "config").mkdir(mode=0o700, exist_ok=True)
                self.archive.verify_workspace(self.owner, self.id)
            env["CLAUDE_CONFIG_DIR"] = str(self.root / "config")
        if base_url:
            env["ANTHROPIC_BASE_URL"] = base_url
            env["ANTHROPIC_API_KEY"] = "offline-fixture"
        if deepseek_key:
            long_model = DEEPSEEK_MODEL + "[1m]"
            env.update(
                ANTHROPIC_BASE_URL=DEEPSEEK_URL,
                ANTHROPIC_AUTH_TOKEN=deepseek_key,
                ANTHROPIC_MODEL=long_model,
                ANTHROPIC_DEFAULT_SONNET_MODEL=long_model,
                ANTHROPIC_DEFAULT_OPUS_MODEL=long_model,
                ANTHROPIC_DEFAULT_HAIKU_MODEL=DEEPSEEK_MODEL,
                CLAUDE_CODE_SUBAGENT_MODEL=DEEPSEEK_MODEL,
                CLAUDE_CODE_AUTO_COMPACT_WINDOW="786432",
                MAX_THINKING_TOKENS="0",
                CLAUDE_CODE_MAX_RETRIES="0",
            )
        extra = self.turn_extra(req)
        if extra and len(extra.encode()) <= MAX_LAUNCH_EXTRA:
            env["CLAUDE_CODE_EXTRA_BODY"] = extra
        if self.legacy_cache:
            env["DISABLE_PROMPT_CACHING"] = "1"
        if req.short_cache:
            env["FORCE_PROMPT_CACHING_5M"] = "1"
        # A slot with a bound egress proxy must leave only through it. The
        # binding is checked on every launch, never cached across processes.
        try:
            env = apply_proxy(env)
        except ValueError:
            raise Failure(503, "出口代理配置无效，已拒绝启动。") from None
        # Only cwd and the CLI profile must survive. Inputs to the transient
        # bridge, prompts in launch options and caches must not enter the index.
        self.folder = self.scratch / uuid.uuid4().hex
        self.folder.mkdir(mode=0o700)
        cmd = [
            cli,
            "--restricted",
            "--settings",
            '{"disableAllHooks":true,"autoMemoryEnabled":false}',
            "-p",
            "--model",
            long_model if deepseek_key else cli_model_id(req.model),
            "--tools",
            "",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--verbose",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--include-partial-messages",
            "--max-turns",
            "32",
            "--resume" if self.resuming else "--session-id",
            self.id,
        ]
        if req.import_history:
            history = (
                req.import_seed if req.import_seed is not None else req.messages[:-1]
            )
            if req.results:
                # A timed-out call and its results belong to the seed. Only
                # the separate, new user text goes to the CLI's live input.
                blocks = req.messages[-1]["content"][: len(req.results)]
                history.append({"role": "user", "content": blocks})
            self.seed = seed_transcript(self.folder, history, req.tools)
            cmd += ["--resume", str(self.seed), "--fork-session"]
        if req.effort:
            cmd += ["--effort", req.effort]
        if req.system:
            system_file = self.folder / "system.txt"
            fd = os.open(
                system_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
            with os.fdopen(fd, "w", encoding="utf8", newline="") as stream:
                stream.write(req.system)
            cmd += ["--system-prompt-file", str(system_file)]
        if req.tools:
            publish(
                self.folder / "tools.json",
                {
                    "tools": self.bridge_tools(req),
                    "dynamic": "ToolSearch" in req.tools,
                    "timeout": timeout + 20,
                },
            )
            config = {
                "mcpServers": {
                    "slot": {
                        "command": sys.executable,
                        "args": ["-I", "-B", str(HERE / "bridge.py"), str(self.folder)],
                    }
                }
            }
            cfg = self.folder / "mcp.json"
            publish(cfg, config)
            cmd += [
                "--mcp-config",
                str(cfg),
                "--allowedTools",
                ",".join(PREFIX + n for n in req.public_names),
            ]
        with self.lock:
            if self.closed:
                raise Failure(503, "Slot closed")
            observe = None
            if (
                self.quota_cache is not None
                and self.official is not None
                and policy is not None
            ):
                observe = self.quota_cache.passive(Path(env["HOME"]), self.id)
            try:
                self.terminal = (
                    Terminal(cmd, str(self.root), env, official=self.official)
                    if self.official is not None
                    else Terminal(cmd, str(self.root), env)
                )
            except IntegrityError:
                raise Failure(503, "Claude Code integrity check failed") from None
            self.cli_idle = False
            self.discard_cli = False
            self.process_tokens = req.tokens
            self.process_profile = req.profile
            self.process_privacy = policy
            self.process_extra = env.get("CLAUDE_CODE_EXTRA_BODY", "")
            self.process_short_cache = req.short_cache
            proc = self.terminal.process
            self.events = self.read_cli(proc, observe)
        if self.warming:
            # A protocol handshake starts the official client without injecting a
            # fabricated user turn or submitting a model request.
            self.deadline = time.monotonic() + 30
            proc.stdin.write(
                b'{"type":"control_request","request_id":"slot-init","request":{"subtype":"initialize"}}\n'
            )
            if next(self.events)["type"] != "ready":
                raise upstream("Unexpected CLI initialization")
            self.cli_idle = True
            self.warm_until = time.monotonic() + 120
        else:
            self.configure_turn(req)
            self.feed(proc, req.prompt)

    @staticmethod
    def bridge_tools(req):
        return [{**tool, "name": bridge_name(name)} for name, tool in req.tools.items()]

    def refresh_catalog(self, req):
        # Accept an updated catalog only after the CLI has asked its own
        # MCP server for the new list. Keep all old calls paused meanwhile.
        revision = uuid.uuid4().hex
        publish(
            self.folder / "catalog.next",
            {"tools": self.bridge_tools(req), "revision": revision},
        )
        ready = self.folder / "tools.ready"
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if (
                ready.exists()
                and json.loads(ready.read_text(encoding="utf-8")) == revision
            ):
                return
            if self.terminal.process.poll() is not None:
                break
            time.sleep(0.01)
        raise upstream("CLI did not acknowledge the updated MCP catalog")

    def bind_catalog(self, req):
        """Restore only visibility, never definitions, from a profile-bound bitset."""
        if not (self.loaded_mask or req.loaded_tools):
            return
        names = sorted(req.tools)
        if self.loaded_mask and not self.loaded_tools:
            # A restored session must match the archived profile exactly.
            # Only a live, waiting search can subsequently expand that catalog.
            mask = int.from_bytes(self.loaded_mask, "little")
            self.loaded_tools = {
                name for i, name in enumerate(names) if mask & (1 << i)
            }
        if req.import_history:
            self.loaded_tools.update(req.loaded_tools)
        for found in req.references.values():
            self.loaded_tools.update(found)
        if self.loaded_tools:
            mask = sum(
                1 << i for i, name in enumerate(names) if name in self.loaded_tools
            )
            self.loaded_mask = mask.to_bytes(32, "little")

    def turn_extra(self, req):
        # MCP returns text, not Anthropic's typed tool_reference. Mark only
        # previously selected client tools as loaded on this session's wire.
        # Keep the original declarations unchanged for admission and replay.
        if not self.legacy_cache and not self.loaded_tools:
            return req.extra
        extra = json.loads(req.extra or "{}")
        if self.loaded_tools:
            selected = {PREFIX + bridge_name(name) for name in self.loaded_tools}
            for definition in extra.get("tools", ()):
                if definition["name"] in selected:
                    definition.pop("defer_loading", None)
        if self.legacy_cache:
            # Older CLI transcripts can contain a caller's 5m or 1h block.
            # A new system breakpoint could conflict with either. Use a single
            # automatic trailing 5m breakpoint, which never enters the transcript.
            extra["cache_control"] = {"type": "ephemeral", "ttl": "5m"}
        return encode(extra)

    def configure_turn(self, req, *, followup=None):
        """Switch only validated, per-turn model fields, never arbitrary CLI settings."""
        extra = self.turn_extra(req)
        change_ttl = req.short_cache != self.process_short_cache
        if (
            extra == self.process_extra
            and not change_ttl
            and not followup
            and not req.refresh_tools
        ):
            return
        # Waiting on the CLI acknowledgement is essential while an MCP tool is
        # pending. Publishing the result first could reapply a previous force
        # choice and accidentally trigger another call. An empty object resets
        # prior options (including tools, temperature and structured output).
        self.config_request = uuid.uuid4().hex
        self.deadline = time.monotonic() + 12
        try:
            # An additional user message must stay separate from the untrusted
            # MCP output. Queue it while the tool is paused. The following
            # control reply confirms the CLI consumed stdin before we unblock it.
            queued = [self.user_event(followup)] if followup else []
            env = {"CLAUDE_CODE_EXTRA_BODY": extra or "{}"}
            if change_ttl:
                env["FORCE_PROMPT_CACHING_5M"] = "1" if req.short_cache else "0"
            settings = {"env": env}
            if req.refresh_tools:
                self.refresh_catalog(req)
                settings["permissions"] = {
                    "allow": [PREFIX + name for name in req.public_names]
                }
            self.write(
                self.terminal.process,
                *queued,
                {
                    "type": "control_request",
                    "request_id": self.config_request,
                    "request": {
                        "subtype": "apply_flag_settings",
                        "settings": settings,
                    },
                },
            )
            if next(self.events)["type"] != "configured":
                raise upstream("Claude Code did not accept the turn options")
            self.process_extra = extra
            self.process_short_cache = req.short_cache
            if req.refresh_tools:
                self.process_profile = req.profile
        finally:
            self.config_request = None

    @staticmethod
    def user_event(prompt):
        return {"type": "user", "message": {"role": "user", "content": prompt}}

    @staticmethod
    def feed(proc, prompt):
        Slot.write(proc, Slot.user_event(prompt))

    @staticmethod
    def write(proc, *events):
        # One writer for ordered newline-delimited records. Keep stdin open.
        # Finish serialization before writing a single byte. A malformed
        # Unicode string must never leave a partial record on a warm pipe.
        with io.BytesIO() as encoded:
            for event in events:
                for chunk in json_chunks(event):
                    encoded.write(chunk)
                encoded.write(b"\n")
            raw = encoded.getvalue()

        def feed():
            try:
                data = memoryview(raw)
                while data:
                    n = proc.stdin.write(data)
                    if not n:
                        break
                    data = data[n:]
            except (OSError, ValueError):
                pass

        threading.Thread(target=feed, daemon=True).start()

    def read_cli(self, proc, observe=None):
        buf = bytearray()
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            while True:
                if self.waiting_result is not None:
                    # Some CLI versions aggregate acknowledgements. A soft
                    # timeout must not close this generator or lose partial JSON.
                    wait = self.waiting_result[1] - time.monotonic()
                    if wait <= 0 or not sel.select(wait):
                        yield {"type": "receipt_timeout"}
                        continue
                elif self.discard_cli:
                    # An unexpected callback can block the CLI before its
                    # result frame. Do not wait out the entire tool deadline.
                    self._check_unclaimed_tools()
                    if not sel.select(min(remaining(self.deadline), 0.1)):
                        continue
                elif not sel.select(remaining(self.deadline)):
                    raise Failure(504, "CLI response timed out")
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > 16_777_216:
                    raise upstream("Oversized CLI event")
                while (pos := buf.find(b"\n")) >= 0:
                    line = bytes(buf[:pos])
                    del buf[: pos + 1]
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        raise upstream("Malformed CLI event")
                    if obj.get("parent_tool_use_id"):
                        continue
                    if obj.get("type") == "user" and self.waiting_result is not None:
                        if self._confirmed_result(obj, self.waiting_result[0]):
                            yield {"type": "receipt_seen"}
                        continue
                    # Inspect only top-level frames from the verified process,
                    # never model content, MCP results or the emitted API stream.
                    init = obj.get("type") == "system" and obj.get("subtype") == "init"
                    if observe and (init or obj.get("type") == "rate_limit_event"):
                        try:
                            observe(line, self.started)
                        except Exception:  # Never interrupt a paid turn for reporting.
                            observe = None
                    # The CLI can also send system/init on a subsequent
                    # prompt. Only a fresh process has a startup interval.
                    if init and not self.warming and not self.reused:
                        self.mark("cli_init_ms")
                    if (
                        obj.get("type") in ("stream_event", "result")
                        and obj.get("session_id", self.id) != self.id
                    ):
                        raise upstream("Unexpected CLI session ID")
                    if obj.get("type") == "control_response" and self.config_request:
                        response = obj.get("response", {})
                        if response.get("request_id") == self.config_request:
                            if response.get("subtype") != "success":
                                raise upstream("Claude Code rejected the turn options")
                            yield {"type": "configured"}
                        continue
                    if obj.get("type") == "control_response" and self.warming:
                        response = obj.get("response", {})
                        if response.get("request_id") == "slot-init":
                            if response.get("subtype") != "success":
                                raise upstream("Claude Code initialization failed")
                            self.discovered_models = cli_models(
                                response.get("response")
                            )
                            yield {"type": "ready"}
                        continue
                    if obj.get("type") == "result":
                        if obj.get("is_error"):
                            if (
                                self.resuming
                                and self.archive
                                and obj.get("num_turns") == 0
                            ):
                                self.interruption = "history_unavailable"
                                raise Failure(
                                    409,
                                    "The CLI could not resume this session. No automatic replay.",
                                )
                            # The CLI's free-form result and api_error_params can
                            # contain parts of the input. Return only a fixed
                            # classification so clients do not retry a bad request.
                            if (
                                type(obj.get("api_error_status")) is int
                                and obj["api_error_status"] == 400
                                and obj.get("api_error_type") == "invalid_request_error"
                            ):
                                raise Failure(
                                    400,
                                    "Claude Code rejected the request. Check messages, tools and model options.",
                                )
                            raise upstream(
                                "Claude Code failed. Check credentials, model access and limits."
                            )
                        yield {"type": "cli_end"}
                        continue
                    if obj.get("type") == "stream_event":
                        yield obj["event"]
        raise upstream("Claude Code stopped before completing the turn")

    def end_process(self):
        with self.lock:
            if self.terminal:
                self.terminal.close(idle=self.cli_idle and not self.pending)
                self.terminal = None
                self.process_privacy = None
                with contextlib.suppress(ValueError):
                    self.events.close()
                self.events = None
                if self.archive and hasattr(self, "folder"):
                    shutil.rmtree(self.folder, ignore_errors=True)

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
        self.end_process()
        self.tmp.cleanup()
        if self.archive and not self.version:
            self.archive.remove_workspace(self.owner, self.id)

    def _check_unclaimed_tools(self):
        folder = getattr(self, "folder", None)
        try:
            if not self.pending and (
                folder is None or not any(p.suffix == ".call" for p in folder.iterdir())
            ):
                return
        except OSError:
            pass
        self.interruption = "tool_interrupted"
        raise upstream("Unexpected MCP callback after a non-tool stop")

    def _confirmed_result(self, event, identity):
        # Only a CLI receipt on this session can release the next result.
        # Do not inspect tool output, user text or nested agent messages.
        message = event.get("message")
        if (
            event.get("type") != "user"
            or event.get("parent_tool_use_id") is not None
            or event.get("session_id") != self.id
            or not isinstance(message, dict)
            or message.get("role") != "user"
        ):
            return False
        parts = message.get("content")
        return isinstance(parts, list) and any(
            isinstance(part, dict)
            and part.get("type") == "tool_result"
            and part.get("tool_use_id") == identity
            for part in parts
        )

    def _readers(self):
        # Validate all present callbacks before accepting any of them, including
        # callbacks that arrived while the client was executing its own tools.
        arrived = {}
        for path in self.folder.glob("*.call"):
            payload = json.loads(path.read_text(encoding="utf8"))
            identity = payload["id"]
            if identity not in self.outstanding or identity in arrived:
                raise upstream("Unexpected MCP receipt")
            block = self.outstanding[identity]
            if payload["name"] != bridge_name(block["name"]) or not _same_arguments(
                payload["input"], block["input"]
            ):
                raise upstream("MCP arguments changed")
            arrived[identity] = path
        for identity, path in arrived.items():
            public = self.outstanding.pop(identity)["id"]
            path.rename(path.with_suffix(".accepted"))
            self.readers[public] = (identity, path.with_suffix(".reply"))

    def _wait_for_reader(self, deadline):
        while not self.readers:
            if time.monotonic() >= deadline:
                raise upstream("MCP confirmation missing")
            self._readers()
            if not self.readers:
                time.sleep(0.004)

    def _prefer_reader(self, preferred, deadline):
        # Siblings can appear in waves. Reset the short grace interval on
        # progress only. A CLI with a serial or bounded dispatch window must
        # be able to consume an active result to request another one.
        idle = time.monotonic() + 0.05
        while self.outstanding:
            before = len(self.outstanding)
            self._readers()
            if preferred in self.readers:
                return
            now = time.monotonic()
            if len(self.outstanding) < before:
                idle = now + 0.05
            if now >= min(deadline, idle):
                return
            time.sleep(0.002)

    def capture(self, calls):
        self.outstanding = dict(calls)
        self.readers = {}
        try:
            self._wait_for_reader(time.monotonic() + 10)
        except Exception:
            self.interruption = "tool_interrupted"
            self.discard_cli = True
            raise
        self.pending = dict.fromkeys(b["id"] for b in calls.values())

    def _confirm_result(self, identity, deadline):
        # Publishing files in order is insufficient. The stdio reader threads
        # may wake out of order. Use the CLI's own acknowledgement between
        # concurrent reads. Single and serial receipts need no round trip.
        self.waiting_result = (identity, min(deadline, time.monotonic() + 0.25))
        try:
            event = next(self.events)
            if event["type"] == "receipt_timeout":
                return False
            if event["type"] != "receipt_seen":
                raise upstream("Unexpected CLI event during tool delivery")
            return True
        finally:
            self.waiting_result = None

    def deliver(self, results):
        if not self.pending or results.keys() != self.pending.keys():
            raise Failure(409, "Missing or mismatched tool results")
        remaining_ids = dict.fromkeys(results)
        start = time.monotonic()
        deadline = start + 30
        order_deadline = start + 0.5
        confirm = True
        try:
            while remaining_ids:
                self._wait_for_reader(deadline)
                if self.outstanding:
                    self._prefer_reader(next(iter(remaining_ids)), start + 0.25)
                # A serial CLI (or a full parallel window) needs one of the
                # active results before it can ask for the next one. Never
                # block on an inactive ID or change which call owns the data.
                public = next(k for k in remaining_ids if k in self.readers)
                identity, path = self.readers.pop(public)
                publish(path, results[public])
                del remaining_ids[public]
                if confirm and self.readers and time.monotonic() < order_deadline:
                    confirm = self._confirm_result(identity, order_deadline)
        except Exception:
            # The CLI may already have consumed part of the batch. Do not
            # accept another delivery, even when the client retries it.
            self.interruption = "tool_interrupted"
            self.discard_cli = True
            raise
        finally:
            self.pending.clear()

    def turn(self, req, emit):
        self.discard_cli = False
        programs = set(self.pending_programs.values()) if req.live_results else set()
        self.pending_programs = {}
        self.pending_container = None
        self.pending_skills = None
        if req.live_results:
            self.configure_turn(req, followup=req.prompt)
            self.deliver(req.live_results)
        self.mark("dispatch_ms")
        ends = time.monotonic() + TURN_MAX_SECONDS
        calls = {}
        drafts = []
        # Keep only bounded split positions, never raw client-tool events.
        # A refused call or a missing MCP receipt must remain invisible.
        argument_cuts = {}
        remaining_cuts = 256
        deferred = []

        def text_event(event):
            # Preserve order when the model emits text after a pending tool.
            if calls:
                deferred.append(event)
            else:
                emit(event)

        msg = None
        current = None
        index = None
        reason = None
        hosted = []
        usage_details = {}
        while True:
            # Long PDFs can keep producing valid output far past three minutes.
            # Only real stream events renew inactivity, never CLI log traffic.
            self.deadline = min(ends, time.monotonic() + TURN_IDLE_SECONDS)
            remaining(self.deadline)
            e = next(self.events)
            remaining(self.deadline)
            kind = e["type"]
            if kind == "cli_end":
                raise upstream("CLI did not return a model stream")
            if kind == "message_start":
                self.mark("message_start_ms")
                if self.seed is not None:
                    self.seed.unlink(missing_ok=True)
                    self.seed = None
                if msg:
                    raise upstream("Unexpected second message")
                usage = e["message"].get("usage", {})
                usage_details.update(_public_fields(usage, _USAGE_DETAILS))
                self.meter_cache = _meter_cache(usage)
                self.meter_model = e["message"].get("model")
                self.meter_usage = {
                    k: usage[k]
                    for k in (
                        "input_tokens",
                        "output_tokens",
                        "cache_read_input_tokens",
                        "cache_creation_input_tokens",
                    )
                    if type(usage.get(k)) is int and usage[k] >= 0
                }
                message_id = e["message"].get("id")
                if not isinstance(message_id, str) or not re.fullmatch(
                    r"msg_[a-zA-Z0-9_-]{1,160}", message_id
                ):
                    message_id = "msg_" + secrets.token_hex(12)
                msg = {
                    **_public_fields(e["message"], _MESSAGE_FIELDS),
                    "id": message_id,
                    "model": req.model,
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {**self.meter_usage, **usage_details},
                }
                emit(
                    {
                        "type": kind,
                        "message": {**msg, "content": [], "usage": msg["usage"].copy()},
                    }
                )
            elif kind == "content_block_start":
                if current is not None:
                    raise upstream("Missing content block stop")
                raw = e["content_block"]
                if self.first_block_kind is None:
                    self.mark("first_block_ms")
                    if raw["type"] in THOUGHT_BLOCKS:
                        self.first_block_kind = "thinking"
                    elif raw["type"] in ("tool_use", "server_tool_use"):
                        self.first_block_kind = "tool"
                    elif raw["type"] == "text":
                        self.first_block_kind = "text"
                    else:
                        self.first_block_kind = "other"
                index = len(msg["content"])
                if raw["type"] == "text":
                    current = {"type": "text", "text": raw.get("text", "")}
                    if raw.get("citations"):
                        current["citations"] = list(raw["citations"])
                    text_event(
                        {"type": kind, "index": index, "content_block": current.copy()}
                    )
                elif raw["type"] == "tool_use":
                    name = req.public_names.get(raw["name"].removeprefix(PREFIX))
                    if (
                        not raw["name"].startswith(PREFIX)
                        or name not in req.tools
                        or name not in req.allowed_tools
                        or not isinstance(raw.get("id"), str)
                        or not raw["id"]
                        or raw["id"] in calls
                    ):
                        raise upstream("Unexpected tool requested")
                    current = {
                        "type": "tool_use",
                        "id": "toolu_" + secrets.token_hex(16),
                        "name": name,
                        "input": raw.get("input", {}),
                    }
                    try:
                        caller = tool_caller(raw.get("caller"))
                    except ValueError:
                        raise upstream("Invalid programmatic tool caller") from None
                    version = caller_version(caller["type"]) if caller else "direct"
                    if version not in req.callers.get(name, ("direct",)) or (
                        caller and caller["tool_id"] not in programs
                    ):
                        raise upstream(
                            "Tool caller does not match the active declaration"
                        )
                    if caller:
                        current["caller"] = caller
                    elif raw.get("caller") is not None:
                        current["caller"] = {"type": "direct"}
                    calls[raw["id"]] = current
                    args = ""
                elif raw["type"] in ASSISTANT_DATA:
                    if raw["type"] in ("thinking", "redacted_thinking") and (
                        not req.show_thinking
                        or getattr(req, "path", None) != "/v1/messages"
                    ):
                        current = None
                        continue
                    if raw["type"] == "server_tool_use":
                        server_name = raw.get("name")
                        if server_name in (
                            "bash_code_execution",
                            "text_editor_code_execution",
                        ):
                            server_name = "code_execution"
                        if (
                            server_name not in req.hosted
                            or server_name not in req.allowed_tools
                        ):
                            raise upstream("Unexpected server tool requested")
                        if req.choice["type"] == "none" or (
                            req.choice["type"] == "tool"
                            and server_name != req.choice["name"]
                        ):
                            raise upstream("Model returned a disallowed server tool")
                        if raw["name"] == "code_execution" and req.callers:
                            if (
                                not isinstance(raw.get("id"), str)
                                or raw["id"] in programs
                            ):
                                raise upstream("Invalid code execution identifier")
                            programs.add(raw["id"])
                        hosted.append(server_name)
                    current = dict(raw)
                    args = ""
                    text_event(
                        {"type": kind, "index": index, "content_block": current.copy()}
                    )
                else:
                    raise upstream("Unsupported provider block")
            elif kind == "content_block_delta" and current:
                d = e["delta"]
                if current["type"] == "text" and d["type"] == "text_delta":
                    current["text"] += d["text"]
                    text_event({"type": kind, "index": index, "delta": d})
                elif current["type"] == "text" and d["type"] == "citations_delta":
                    current.setdefault("citations", []).append(d["citation"])
                    text_event({"type": kind, "index": index, "delta": d})
                elif (
                    current["type"] in ("tool_use", "server_tool_use")
                    and d["type"] == "input_json_delta"
                ):
                    fragment = d["partial_json"]
                    if (
                        current["type"] == "tool_use"
                        and args
                        and fragment
                        and remaining_cuts
                    ):
                        argument_cuts.setdefault(current["id"], []).append(len(args))
                        remaining_cuts -= 1
                    args += fragment
                    if current["type"] == "server_tool_use":
                        text_event({"type": kind, "index": index, "delta": d})
                elif current["type"] == "thinking" and d["type"] in (
                    "thinking_delta",
                    "signature_delta",
                ):
                    field = "thinking" if d["type"] == "thinking_delta" else "signature"
                    current[field] = current.get(field, "") + d[field]
                    text_event({"type": kind, "index": index, "delta": d})
                elif (
                    current["type"] == "compaction" and d["type"] == "compaction_delta"
                ):
                    current["content"] = (current.get("content") or "") + d["content"]
                    text_event({"type": kind, "index": index, "delta": d})
                else:
                    raise upstream("Unexpected content delta from CLI")
            elif kind == "content_block_stop" and current:
                if current["type"] == "tool_use":
                    # A client tool can be truncated or refused. Wait for
                    # the final stop and usage before parsing its arguments.
                    drafts.append((current, args))
                else:
                    if current["type"] == "server_tool_use":
                        _tool_input(current, args)
                    text_event({"type": kind, "index": index})
                msg["content"].append(current)
                current = None
            elif kind == "message_delta":
                msg.update(_public_fields(e, _MESSAGE_FIELDS))
                msg.update(_public_fields(e["delta"], _MESSAGE_FIELDS))
                usage_details.update(_public_fields(e.get("usage", {}), _USAGE_DETAILS))
                stop = e["delta"].get("stop_reason")
                msg["stop_sequence"] = e["delta"].get(
                    "stop_sequence", msg["stop_sequence"]
                )
                # Usage snapshots are cumulative within a model message. DeepSeek
                # defines the final snapshot as authoritative, including zeros.
                for k in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                ):
                    value = e.get("usage", {}).get(k)
                    if (
                        type(value) is int
                        and value >= 0
                        and (
                            value
                            or k == "output_tokens"
                            or req.model == DEEPSEEK_MODEL
                            or k not in self.meter_usage
                        )
                    ):
                        self.meter_usage[k] = value
                # A sparse final usage delta can omit either TTL counter.
                for k, value in _meter_cache(e.get("usage", {})).items():
                    if value or k not in self.meter_cache:
                        self.meter_cache[k] = value
                msg["usage"] = {**self.meter_usage, **usage_details}
                if reason and stop and reason != stop:
                    raise upstream("Conflicting model stop reasons")
                reason = stop or reason
            elif kind == "message_stop":
                break
        stopped = reason in ("refusal", "max_tokens")
        suppressed = stopped and bool(calls)
        if suppressed:
            # These are not handoffs. A final tool draft may even lack its
            # block stop. Preserve every other block and its public SSE index.
            if current and current["type"] != "tool_use":
                raise upstream("Incomplete model response")
            current = None
            retained = []
            indices = {}
            for i, block in enumerate(msg["content"]):
                if block["type"] != "tool_use":
                    indices[i] = len(retained)
                    retained.append(block)
            msg["content"] = retained
            for event in deferred:
                event["index"] = indices[event["index"]]
            calls.clear()
        if not msg or not reason or current or bool(calls) != (reason == "tool_use"):
            raise upstream("Incomplete model response")
        names = [b["name"] for b in calls.values()] + hosted
        choice = req.choice
        if names and (
            choice["type"] == "none"
            or (choice["type"] == "tool" and any(n != choice["name"] for n in names))
            or (choice.get("disable_parallel_tool_use") and len(calls) > 1)
        ):
            raise upstream("Model returned disallowed tool calls")
        if not names and reason == "end_turn" and choice["type"] in ("any", "tool"):
            raise upstream("Model did not return the required tool")
        if req.contract and not calls and reason in ("end_turn", "stop_sequence"):
            body = "".join(b["text"] for b in msg["content"] if b["type"] == "text")
            try:
                value = json.loads(body, parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                raise upstream("Model did not return valid structured JSON") from None
            if not contracts.matches(req.contract, value):
                raise upstream("Model output did not match the requested JSON schema")
        if calls:
            for block, args in drafts:
                _tool_input(block, args)
                contract = req.strict.get(block["name"])
                if contract and not contracts.matches(contract, block["input"]):
                    raise upstream(
                        "Tool input did not match the requested strict schema"
                    )
                builtin = req.builtins.get(block["name"])
                if builtin and not valid_builtin_arguments(builtin, block["input"]):
                    raise upstream("Invalid client tool arguments")
                if "tool_id" in block.get("caller", {}):
                    self.pending_programs[block["id"]] = block["caller"]["tool_id"]
            if self.pending_programs:
                container = msg.get("container")
                key = container.get("id") if isinstance(container, dict) else container
                if not isinstance(key, str) or not re.fullmatch(
                    r"[0-9A-Za-z_.-]{1,256}", key
                ):
                    raise upstream("Missing programmatic tool container")
                self.pending_container = key
                self.pending_skills = req.container_skills
            self.capture(calls)
            original_args = {block["id"]: raw for block, raw in drafts}
            for i, b in enumerate(msg["content"]):
                if b["type"] == "tool_use":
                    deferred.append(
                        {
                            "type": "content_block_start",
                            "index": i,
                            "content_block": {**b, "input": {}},
                        }
                    )
                    # Only split the re-encoded, validated object. Never forward
                    # overwritten duplicate keys or internal receipt metadata.
                    encoded = json.dumps(
                        b["input"], ensure_ascii=False, separators=(",", ":")
                    )
                    cuts = ()
                    if encoded == original_args.get(b["id"]):
                        cuts = argument_cuts.get(b["id"], ())
                    start = 0
                    for end in (*cuts, len(encoded)):
                        deferred.append(
                            {
                                "type": "content_block_delta",
                                "index": i,
                                "delta": {
                                    "type": "input_json_delta",
                                    "partial_json": encoded[start:end],
                                },
                            }
                        )
                        start = end
                    deferred.append({"type": "content_block_stop", "index": i})
        else:
            if stopped and req.tools:
                # A stray callback can also arrive without a public draft.
                # Require a clean CLI result before allowing any reuse.
                self.discard_cli = True
                self._check_unclaimed_tools()
            if next(self.events)["type"] != "cli_end":
                raise upstream("Unexpected follow-up turn")
            if self.discard_cli:
                self._check_unclaimed_tools()
                self.discard_cli = suppressed
            self.cli_idle = True
            self.warm_until = 0 if self.discard_cli else time.monotonic() + 120
        for event in sorted(deferred, key=lambda e: e["index"]):
            emit(event)
        msg["stop_reason"] = reason
        return msg
