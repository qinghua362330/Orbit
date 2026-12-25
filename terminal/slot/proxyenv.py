"""Egress proxy binding for the official CLI inside one slot guest.

The controller hands the managed gateway a validated proxy URL over its
private stdin configuration. The gateway stores it in a 0600 file in the
guest HOME because the other process that launches the official CLI
(attach.py, started by the host PTY over `docker exec`) does not inherit the
gateway's environment.

Every Claude Code process then only finds proxy variables in its own
environment, so a bound slot can never silently leave through the host IP.
The credential never appears in a log, a header, a command line or a reply.
"""

import os
import re
import stat
import tempfile
from pathlib import Path

# A validated endpoint written by the controller. ASCII without spaces.
URL = re.compile(r"(?:socks5h|socks5|http)://[!-~]{4,2040}")
NAMES = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
# Never proxy the local slot gateway on 127.0.0.1:8787 (or the mock model).
BYPASS = "127.0.0.1,localhost,::1"


def valid(url):
    return isinstance(url, str) and URL.fullmatch(url) is not None


def path(home=None):
    return (Path(home) if home is not None else Path.home()) / ".config" / "orbit" / "proxy"


def read(home=None):
    """The bound proxy URL, or None when this slot has no egress proxy."""
    file = path(home)
    try:
        fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise ValueError("Unreadable proxy binding") from None
    with os.fdopen(fd, encoding="utf8") as stream:
        state = os.fstat(fd)
        if (
            not stat.S_ISREG(state.st_mode)
            or state.st_uid != os.getuid()
            or state.st_nlink != 1
            or state.st_mode & 0o077
        ):
            raise ValueError("Unsafe proxy binding")
        url = stream.read(4096).strip()
    if not valid(url):
        raise ValueError("Invalid proxy binding")
    return url


def write(url, home=None):
    """Atomically replace the binding with one private file."""
    if not valid(url):
        raise ValueError("Invalid proxy URL")
    file = path(home)
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = file.parent.lstat()
    if not stat.S_ISDIR(state.st_mode) or state.st_uid != os.getuid():
        raise ValueError("Unsafe proxy directory")
    fd, partial = tempfile.mkstemp(dir=str(file.parent), prefix=".proxy-")
    try:
        with os.fdopen(fd, "w", encoding="utf8") as stream:
            stream.write(url + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(partial, file)
    except BaseException:
        os.unlink(partial)
        raise
    return url


def clear(home=None):
    """Remove the binding. Returns True when a file was removed."""
    file = path(home)
    try:
        file.unlink()
    except FileNotFoundError:
        return False
    return True


def env(url, base=None):
    """A child environment that can only reach the network through `url`."""
    child = dict(base or {})
    if url is None:
        return child
    for name in NAMES:
        child[name] = url
    child["NO_PROXY"] = BYPASS
    child["no_proxy"] = BYPASS
    return child


def apply(environment, home=None):
    """Add the bound proxy to an already prepared child environment."""
    return env(read(home), environment)
