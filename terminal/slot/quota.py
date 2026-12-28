"""Guest-local plan information and explicit Claude Code quota checks.

The plan lookup is independent of the SDK quota pipe. Never send a prompt,
read a transcript or expose identity or diagnostic fields in either reply.
"""

import contextlib
import json
import os
import selectors
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime

import privacy
from official import CLI_PATH
from terminal import Terminal

TIMEOUT = 12
MAX_OUTPUT = 2 * 1024 * 1024
WINDOWS = ("five_hour", "seven_day", "seven_day_sonnet", "seven_day_opus")
_PLANS = ("free", "pro", "max", "team", "enterprise")
_MAX_TIERS = ("default_claude_max_5x", "default_claude_max_20x")
_PROFILE_LIMIT = 256 * 1024


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _invalid(_):
    raise ValueError


def status_json(data):
    """Reject ambiguous metadata, including duplicate nested JSON fields."""
    obj = json.loads(
        data.decode("utf8"), object_pairs_hook=_unique, parse_constant=_invalid
    )
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def _file_version(info):
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
        or not 0 < info.st_size <= _PROFILE_LIMIT
    ):
        raise ValueError
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size


@contextlib.contextmanager
def _profile(home):
    """Pin the two owned directories. Never follow a substituted link."""
    with contextlib.ExitStack() as stack:

        def directory(path, parent=None):
            fd = os.open(
                path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
            )
            stack.callback(os.close, fd)
            st = os.fstat(fd)
            if st.st_uid != os.getuid() or st.st_mode & 0o022:
                raise ValueError
            return fd, (st.st_dev, st.st_ino)

        root, root_id = directory(home)
        # CLI settings can change on every invocation. Only the credential
        # generation and owned directory identities select a cached result.
        source = None
        try:
            folder, folder_id = directory(".claude", root)
        except FileNotFoundError:
            folder = folder_id = None
        if folder is not None:
            with contextlib.suppress(FileNotFoundError):
                info = os.stat(
                    ".credentials.json", dir_fd=folder, follow_symlinks=False
                )
                source = _file_version(info)
        # A signed-out CLI can create the empty directory on its first run.
        # Verify its safety above, but only pin it when it contains a profile.
        yield (root_id, folder_id if source else None, source), folder


def subscription_version(home):
    with _profile(home) as (version, _):
        return version


def _local_plan(home, version, report):
    """Read only for a confirmed first-party login. No token is used."""
    with _profile(home) as (current, folder):
        if current != version or current[-1] is None:
            raise ValueError
        fd = os.open(
            ".credentials.json",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=folder,
        )
        try:
            info = os.fstat(fd)
            if _file_version(info) != current[-1]:
                raise ValueError
            raw = os.read(fd, _PROFILE_LIMIT + 1)
            if len(raw) != info.st_size or _file_version(os.fstat(fd)) != current[-1]:
                raise ValueError
        finally:
            os.close(fd)
    oauth = status_json(raw).get("claudeAiOauth", {})
    if not isinstance(oauth, dict):
        raise ValueError
    # Compare only in this frame. An inconsistent identity is not a source
    # for filling in a missing plan or multiplier.
    for fields in (("accountUuid", "accountId"), ("orgUuid", "orgId"), ("email",)):
        values = [
            obj[k] for obj in (report, oauth) for k in fields if obj.get(k) is not None
        ]
        if any(not isinstance(v, str) or not v for v in values) or len(set(values)) > 1:
            raise ValueError
    return oauth.get("subscriptionType"), oauth.get("rateLimitTier")


def subscription(report, home, version):
    """Project the CLI report onto the public plan vocabulary, never a default."""
    if report is None:
        return {"status": "unavailable"}
    if report.get("loggedIn") is False:
        return {"status": "signed_out"}
    if report.get("loggedIn") is not True:
        return {"status": "unavailable"}
    if (
        report.get("authMethod") != "claude.ai"
        or report.get("apiProvider") != "firstParty"
        or report.get("apiKeySource") not in (None, "none")
    ):
        return {"status": "unsupported"}
    plan = report.get("subscriptionType")
    tier = report.get("rateLimitTier")
    if version[-1] and (plan is None or (plan == "max" and tier is None)):
        local, local_tier = _local_plan(home, version, report)
        if plan is not None and local not in (None, plan):
            return {"status": "unknown"}
        if plan is None:
            plan = local
        if local == plan and tier is None:
            tier = local_tier
    if plan not in _PLANS:
        return {"status": "unknown"}
    result = {"status": "ok", "subscription_type": plan}
    if plan == "max" and tier in _MAX_TIERS:
        result["rate_limit_tier"] = tier
    if plan == "team" and report.get("seatTier") in ("premium", "standard"):
        result["seat_tier"] = report["seatTier"]
    return result


# Kept in sync with the Rust supervisor's dedicated stateless profile.
OPTIONS = (
    "--restricted",
    "--settings",
    '{"disableAllHooks":true,"autoMemoryEnabled":false}',
    "-p",
    "--tools",
    "",
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--verbose",
    "--input-format",
    "stream-json",
    "--output-format",
    "stream-json",
    "--no-session-persistence",
)


def _empty(status):
    return {"status": status, **dict.fromkeys(WINDOWS)}


class Cache:
    """One in-memory snapshot per guest. Never retain an account identifier."""

    def __init__(self, home=None):
        self._lock = threading.Lock()
        self._refresh = threading.Lock()
        self._profile = home / ".claude" / ".credentials.json" if home else None
        self._version = None
        self.clear()

    def _reset(self, status="empty"):
        self._generation = object()
        self._last = _empty(status)
        self._checked = None
        self._next = 0

    def _sync_profile(self):
        # A CLI running in an existing PTY can change accounts without going
        # through Login. Only compare local file metadata, never open the
        # credential file. A concurrent replacement also invalidates probes.
        if self._profile is None:
            return
        try:
            st = self._profile.lstat()
            version = (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns)
        except FileNotFoundError:
            version = None
        except OSError:
            self._reset("unavailable")
            return
        if self._version != version:
            self._version = version
            self._reset()

    def clear(self, status="empty"):
        with self._lock:
            self._sync_profile()
            self._reset(status)
            return self._view()

    def _view(self, status=None):
        value = self._last.copy()
        if status:
            value["status"] = status
        value["checked_at_ms"] = self._checked
        now = time.time()
        value["stale"] = self._checked is not None and (
            value["status"] != "ok"
            or not 0 <= now * 1000 - self._checked < 300_000
            or any(
                value[k] and value[k]["resets_at"] and value[k]["resets_at"] <= now
                for k in WINDOWS
            )
        )
        return value

    def read(self, status=None):
        with self._lock:
            self._sync_profile()
            return self._view(status)

    def refresh(self, fetch):
        # GET never waits for CLI startup. Do not queue duplicate probes when
        # a user opens the detail page while a fleet refresh is in progress.
        if not self._refresh.acquire(blocking=False):
            return self.read("busy")
        try:
            with self._lock:
                self._sync_profile()
                if time.monotonic() < self._next:
                    return self._view()
                generation = self._generation
            result = fetch()
            with self._lock:
                self._sync_profile()
                if generation is not self._generation:
                    return self._view()
                status = result["status"]
                if status == "busy":
                    return self._view(status)
                if status == "ok":
                    self._last = result
                    self._checked = int(time.time() * 1000)
                elif status in ("signed_out", "unsupported"):
                    self._last = _empty(status)
                    self._checked = None
                else:
                    self._last["status"] = status
                self._next = time.monotonic() + (30 if status == "ok" else 10)
                return self._view()
        finally:
            self._refresh.release()


def _reset(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if when.tzinfo is not None:
            seconds = int(when.timestamp())
            if 0 < seconds < 10_000_000_000:
                return seconds
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _windows(data):
    """SDK utilization is already a percentage. A missing number isn't 0%."""
    if data.get("rate_limits_available") is False:
        return _empty("unsupported")
    result = _empty("unavailable")
    limits = data.get("rate_limits")
    if data.get("rate_limits_available") is not True or not isinstance(limits, dict):
        return result
    for name in WINDOWS:
        entry = limits.get(name)
        if not isinstance(entry, dict):
            continue
        # The authoritative value can be 100 while utilization_precise,
        # intended for display only, is still just below the cap.
        used = entry.get("utilization")
        if type(used) not in (int, float) or not 0 <= used <= 100:
            continue
        result[name] = {
            "used_percentage": used,
            "resets_at": _reset(entry.get("resets_at")),
        }
        result["status"] = "ok"
    return result


def _events(stream, deadline):
    """Bound the whole handshake, not each line or each read separately."""
    pending = bytearray()
    budget = MAX_OUTPUT
    with selectors.DefaultSelector() as sel:
        sel.register(stream, selectors.EVENT_READ)
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not sel.select(left):
                raise TimeoutError
            chunk = os.read(stream.fileno(), min(budget + 1, 65536))
            budget -= len(chunk)
            if not chunk or budget < 0:
                raise ValueError
            pending.extend(chunk)
            while (end := pending.find(b"\n")) >= 0:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                line = bytes(pending[:end])
                del pending[: end + 1]
                if not line.strip():
                    continue
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    raise ValueError
                if obj.get("type") in ("system", "keep_alive", "rate_limit_event"):
                    continue
                if obj.get("type") != "control_response":
                    # Never answer a permission prompt or act on tool output.
                    raise ValueError
                yield obj.get("response")


def _request(proc, events, request):
    key = uuid.uuid4().hex
    frame = {"type": "control_request", "request_id": key, "request": request}
    # Each request fits into one atomic write to an otherwise empty pipe.
    raw = json.dumps(frame).encode() + b"\n"
    if proc.stdin.write(raw) != len(raw):
        raise ValueError
    answer = next(events)
    if not isinstance(answer, dict) or answer.get("request_id") != key:
        raise ValueError
    if answer.get("subtype") != "success":
        raise ValueError
    payload = answer.get("response", {})
    if not isinstance(payload, dict):
        raise ValueError
    return payload


def probe(official, home, env):
    """One explicit subscription read in a disposable, tool-free CLI."""
    if official is None:
        return _empty("unsupported")
    deadline = time.monotonic() + TIMEOUT
    try:
        with tempfile.TemporaryDirectory(prefix="orbit-quota-") as tmp:
            # The CLI treats even an explicit get_usage as nonessential.
            # In 2.1.357 the blanket switch returns null without checking
            # the plan. Keep the validated proxy and enforce each privacy
            # flag independently, only in this single-use control child.
            policy = privacy.default_policy() | {"disable_nonessential_traffic": False}
            child = dict(
                privacy.apply_policy(env, policy),
                HOME=str(home),
                TMPDIR=tmp,
                XDG_CACHE_HOME=os.path.join(tmp, "cache"),
                CLAUDE_CODE_DISABLE_FEATURE_FLAGS="1",
                CLAUDE_CODE_DISABLE_FAST_MODE="1",
                CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL="1",
                ENABLE_CLAUDEAI_MCP_SERVERS="false",
                ENABLE_TOOL_SEARCH="false",
                CLAUDE_CODE_MAX_RETRIES="0",
            )
            term = Terminal([str(CLI_PATH), *OPTIONS], tmp, child, official=official)
            idle = False
            try:
                proc = term.process
                with contextlib.closing(_events(proc.stdout, deadline)) as events:
                    _request(proc, events, {"subtype": "initialize"})
                    data = _request(
                        proc, events, {"subtype": "get_usage", "skip_behaviors": True}
                    )
                    idle = True
                    return _windows(data)
            finally:
                term.close(idle=idle)
    except (TimeoutError, subprocess.TimeoutExpired):
        return _empty("timeout")
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        # No raw errors: initialization and failure details can contain PII.
        return _empty("unavailable")
