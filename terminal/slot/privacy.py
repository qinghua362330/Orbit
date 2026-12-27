"""Per-guest privacy preferences for the unmodified Claude Code client."""

import contextlib
import fcntl
import json
import os
import secrets
import stat
import time
from pathlib import Path

_FILE = ".orbit-privacy.json"
_LIMIT = 4096
_LOCK_TIMEOUT = 0.45
_MAX_REVISION = 2**53 - 1  # Exact integer in the panel's JavaScript runtime.
_FLAGS = {
    "disable_nonessential_traffic": "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    "disable_telemetry": "DISABLE_TELEMETRY",
    "disable_error_reporting": "DISABLE_ERROR_REPORTING",
    "disable_feedback_survey": "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY",
    "disable_feedback_command": "DISABLE_FEEDBACK_COMMAND",
}


def default_policy():
    return dict.fromkeys(_FLAGS, True) | {"revision": 0}


def _validate(value):
    if (
        not isinstance(value, dict)
        or value.keys() != _FLAGS.keys() | {"revision"}
        or any(type(value[key]) is not bool for key in _FLAGS)
        or type(value["revision"]) is not int
        or not 0 <= value["revision"] <= _MAX_REVISION
    ):
        raise ValueError("Invalid privacy policy")
    return value.copy()


def _lock(fd, write):
    # An unrelated process can hold the guest directory lock. Never wait
    # indefinitely here while the caller serializes login and session changes.
    flags = (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB
    deadline = time.monotonic() + _LOCK_TIMEOUT
    delay = 0.001
    while True:
        try:
            fcntl.flock(fd, flags)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(remaining, delay))
            delay = min(delay * 2, 0.01)


@contextlib.contextmanager
def _directory(home, *, write=False):
    # Keep all accesses relative to the same open, owned directory, including
    # renames. A missing file is normal. An insecure or unreadable one is not.
    try:
        fd = os.open(
            Path.home() if home is None else home,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        )
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError("Unsafe guest home")
            # Keep the name linked while the reader verifies the inode. A
            # concurrent rename could otherwise make a valid file look unsafe.
            _lock(fd, write)
            yield fd
        finally:
            os.close(fd)
    except (OSError, ValueError, RecursionError):
        # runtime imports this module, so import its HTTP error type lazily.
        from runtime import Failure

        raise Failure(503, "无法安全读写槽位遥测设置，请检查配置文件。") from None


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate privacy setting")
    return value


def _read(directory):
    try:
        fd = os.open(
            _FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except FileNotFoundError:
        return default_policy()
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
            or not 0 < info.st_size <= _LIMIT
        ):
            raise ValueError("Unsafe privacy file")
        data = os.read(fd, _LIMIT + 1)
        if len(data) != info.st_size:
            raise ValueError("Incomplete privacy file")
    finally:
        os.close(fd)
    return _validate(json.loads(data.decode("utf8"), object_pairs_hook=_unique))


def read_policy(home=None):
    with _directory(home) as directory:
        return _read(directory)


def write_policy(value, home=None):
    """Compare and replace under a cross-process lock on the guest home."""
    from runtime import Failure

    try:
        policy = _validate(value)
    except ValueError:
        raise Failure(400, "请提交全部五个遥测开关和有效的设置版本。") from None
    with _directory(home, write=True) as directory:
        if policy["revision"] != _read(directory)["revision"]:
            raise Failure(409, "遥测设置已更新，请刷新后重试。")
        if policy["revision"] == _MAX_REVISION:
            raise Failure(409, "遥测设置版本已达上限。")
        policy["revision"] += 1
        data = (json.dumps(policy, sort_keys=True) + "\n").encode("utf8")
        tmp = _FILE + "." + secrets.token_hex(16)
        fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        try:
            try:
                if os.write(fd, data) != len(data):
                    raise OSError("Incomplete privacy write")
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, _FILE, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=directory)
            raise
    return policy


def launch_policy(home=None):
    """Keep launches private even if the panel reports a storage error."""
    from runtime import Failure

    try:
        return read_policy(home)
    except Failure:
        return default_policy()


def apply_policy(env, policy):
    child = dict(env)
    child["DISABLE_AUTOUPDATER"] = "1"
    for key, variable in _FLAGS.items():
        if policy["disable_nonessential_traffic"] or policy[key]:
            child[variable] = "1"
        else:
            child.pop(variable, None)
    return child


def apply(env, home=None):
    return apply_policy(env, launch_policy(home))
