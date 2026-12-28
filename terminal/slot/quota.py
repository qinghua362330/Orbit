"""Guest-local plan information, CLI rate-limit events and explicit quota checks.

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
_FRESH_MS = 300_000
PLAN_TTL = 300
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


def login_status(report):
    """Classify only an explicit first-party subscription login as eligible."""
    if report is None:
        return "unavailable"
    if report.get("loggedIn") is False:
        return "signed_out"
    if report.get("loggedIn") is not True:
        return "unavailable"
    if (
        report.get("authMethod") != "claude.ai"
        or report.get("apiProvider") != "firstParty"
        or report.get("apiKeySource") not in (None, "none")
    ):
        return "unsupported"
    return "ok"


def subscription(report, home, version, *, allow_local=True):
    """Project the CLI report onto the public plan vocabulary, never a default."""
    status = login_status(report)
    if status != "ok":
        return {"status": status}
    plan = report.get("subscriptionType")
    tier = report.get("rateLimitTier")
    if (
        allow_local
        and version[-1]
        and (plan is None or (plan == "max" and tier is None))
    ):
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


def inactive_capacity(status="busy"):
    window = status if status in ("busy", "signed_out", "unsupported") else "empty"
    return {"status": status}, {**_empty(window), "checked_at_ms": None, "stale": False}


class _Observer:
    """One pinned CLI process. Its stdin and nested payloads are never parsed."""

    def __init__(self, cache, generation, session_id):
        self.cache = cache
        self.generation = generation
        self.session = session_id
        self.native = False

    def __call__(self, line, started):
        # Re-parse only the bounded candidate line, rejecting duplicate keys
        # without changing the CLI decoder used by the inference stream.
        if len(line) > 65536:
            self.native = False
            return
        try:
            frame = status_json(line)
        except (ValueError, RecursionError):
            self.native = False
            return
        if (
            frame.get("session_id") != self.session
            or frame.get("parent_tool_use_id") is not None
        ):
            return
        if frame.get("type") == "system" and frame.get("subtype") == "init":
            self.native = (
                frame.get("apiKeySource") == "none"
                and ("apiProvider" not in frame or frame["apiProvider"] == "firstParty")
                and ("authMethod" not in frame or frame["authMethod"] == "claude.ai")
            )
            return
        if not self.native or frame.get("type") != "rate_limit_event":
            return
        info = frame.get("rate_limit_info")
        windows = info.get("unifiedWindows") if isinstance(info, dict) else None
        written = _timestamp(frame.get("written_at"))
        if not isinstance(windows, dict) or written is None:
            return
        # In CLI 2.1.357 the outer limit describes a decision. Only the
        # named subwindows report measured fractions, unlike get_usage (%).
        readings = {}
        for name in WINDOWS:
            window = windows.get(name)
            if not isinstance(window, dict):
                continue
            used, reset = window.get("utilization"), window.get("resetsAt")
            if (
                type(used) in (int, float)
                and 0 <= used <= 1
                and type(reset) is int
                and 0 < reset < 10_000_000_000
            ):
                readings[name] = (used * 100, reset)
        if readings:
            self.cache._observe(
                self.generation, started, round(written * 1000), readings
            )


class Cache:
    """One in-memory snapshot per guest. Never retain an account identifier."""

    def __init__(self, home=None):
        self._lock = threading.Lock()
        self._refresh = threading.Lock()
        self._profile = home / ".claude" / ".credentials.json" if home else None
        self._version = None
        self._reset()

    def _reset(self, status="empty"):
        self._generation = object()
        self._last = _empty(status)
        self._bound = None
        self._plan = None
        self._active_at = None
        self._observations = {}
        self._next = 0

    def _sync_profile(self):
        # A CLI running in an existing PTY can change accounts without going
        # through Login. Only compare local file metadata, never open the
        # credential file. A concurrent replacement also invalidates probes.
        if self._profile is None:
            return
        if self._bound is not None:
            try:
                if subscription_version(self._profile.parent.parent) == self._bound:
                    return
            except (OSError, ValueError):
                self._reset("unavailable")
                return
            self._reset()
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
        value = {
            key: entry.copy() if isinstance(entry, dict) else entry
            for key, entry in self._last.items()
        }
        if status:
            value["status"] = status
        now = time.time()
        observed = self._observations
        fresh = {
            k: sample
            for k, sample in observed.items()
            if 0 <= now * 1000 - sample[1] < _FRESH_MS
            and (value[k]["resets_at"] is None or value[k]["resets_at"] > now)
        }
        # An explicit snapshot is one unit. Independent CLI updates must not
        # extend a different window's TTL or hide another, still-fresh window.
        mixed = any(at != self._active_at for at, _ in observed.values())
        if mixed and fresh:
            for k in observed.keys() - fresh.keys():
                value[k] = None
            observed = fresh
        value["checked_at_ms"] = min((t for _, t in observed.values()), default=None)
        value["stale"] = bool(observed) and (
            value["status"] != "ok" or len(fresh) != len(observed)
        )
        return value

    def read(self, status=None):
        with self._lock:
            self._sync_profile()
            return self._view(status)

    def project(self, epoch, version, plan, *, partial=False):
        """Retain only the validated, identity-free plan of an existing probe."""
        with self._lock:
            source = version[-1][:4] if version[-1] else None
            if self._version != source or self._bound not in (None, version):
                self._reset()
            self._version = source
            self._bound = version
            old = self._plan
            now = time.monotonic()
            if partial and old and old[0] == epoch and now < old[1]:
                # The scheduled CLI status can lack the detailed tier. Do not
                # discard, or extend, an earlier verified multiplier for it.
                same = old[2].get("subscription_type") == plan.get("subscription_type")
                if same and old[2].keys() - plan.keys():
                    return
            self._plan = epoch, now + PLAN_TTL, plan.copy()

    def capacity(self, epoch):
        """Memory only. Never wait for an account check or touch guest HOME."""
        if not self._lock.acquire(blocking=False):
            return inactive_capacity()
        try:
            if self._plan:
                observed, expires, plan = self._plan
                if epoch != observed:
                    return inactive_capacity("unknown")
                if time.monotonic() < expires:
                    return plan.copy(), self._view()
            status = self._last["status"]
            if status not in ("signed_out", "unsupported"):
                status = "unknown"
            return {"status": status}, self._view()
        finally:
            self._lock.release()

    def passive(self, home, session_id):
        """Pin this process before launch. No CLI call or credential read."""
        if (
            not session_id
            or self._profile is None
            or home != self._profile.parent.parent
        ):
            return None
        with self._lock:
            self._sync_profile()
            try:
                version = subscription_version(home)
            except (OSError, ValueError):
                return None
            if not version[-1] or version[-1][:4] != self._version:
                return None
            self._bound = version
            return _Observer(self, self._generation, session_id)

    def _observe(self, generation, started, written_ms, readings):
        with self._lock:
            self._sync_profile()
            if generation is not self._generation or (
                self._active_at is not None and started <= self._active_at
            ):
                return
            now = time.time()
            # A frame buffered on an idle CLI pipe can be read on the next
            # turn. Its age starts at the CLI's timestamp, never on receipt.
            if not 0 <= now * 1000 - written_ms < _FRESH_MS:
                return
            for name, (used, reset) in readings.items():
                if reset <= now:
                    continue
                previous = self._observations.get(name)
                if previous:
                    prior = self._last[name]
                    old_reset = prior["resets_at"]
                    if (
                        previous[0] > started
                        or previous[1] > written_ms
                        or (old_reset and reset < old_reset)
                    ):
                        continue
                    current = (
                        old_reset > now
                        if old_reset is not None
                        else now * 1000 - previous[1] < _FRESH_MS
                    )
                    if current and used < prior["used_percentage"]:
                        continue
                    if previous[0] == started and used == prior["used_percentage"]:
                        continue
                self._last["status"] = "ok"
                self._last[name] = {"used_percentage": used, "resets_at": reset}
                self._observations[name] = (started, written_ms)

    def refresh(self, fetch):
        # GET never waits for CLI startup. Do not queue duplicate probes when
        # a user opens the detail page while a fleet refresh is in progress.
        if not self._refresh.acquire(blocking=False):
            return self.read("busy")
        try:
            with self._lock:
                self._sync_profile()
                started = time.monotonic()
                if started < self._next:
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
                    self._active_at = started
                    self._last["status"] = status
                    checked = int(time.time() * 1000)
                    for name in WINDOWS:
                        observed = self._observations.get(name)
                        if observed and observed[0] > started:
                            continue
                        self._last[name] = result.get(name)
                        if self._last[name] is None:
                            self._observations.pop(name, None)
                        else:
                            self._observations[name] = (started, checked)
                elif status in ("signed_out", "unsupported"):
                    self._reset(status)
                elif not any(at > started for at, _ in self._observations.values()):
                    self._last["status"] = status
                self._next = time.monotonic() + (30 if status == "ok" else 10)
                return self._view()
        finally:
            self._refresh.release()


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if when.tzinfo is not None:
            seconds = when.timestamp()
            if 1 <= seconds < 10_000_000_000:
                return seconds
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _reset(value):
    when = _timestamp(value)
    return int(when) if when is not None else None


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


def probe(official, home, env, *, still_idle=None):
    """One subscription read in a disposable, tool-free CLI."""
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
                    if still_idle is not None and not still_idle():
                        idle = True
                        return _empty("busy")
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
