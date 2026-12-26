"""The guest's temporary, sandboxed browser for an owner-initiated sign-in.

Only the official CLI supplies the OAuth URL. The guest never handles refresh
tokens, exports browser storage or accepts generic browser commands.
"""

import base64
import contextlib
import json
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

# -- the official CLI's authorize URL and code ------------------------------

AUTH_URL = re.compile(
    r"https://(?:claude\.com/cai|claude\.ai|platform\.claude\.com)/oauth/authorize"
    r"\?[^\s\x00-\x1f\x7f-\x9f<>\"']+"
)
OSC8_LINK = re.compile(r"\x1b\]8;[^;\x07\x1b]*;([^\x07\x1b]+)(?:\x07|\x1b\\)")
ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
SHORT_AUTH_TOKEN = re.compile(r"^[A-Za-z0-9_-]{44,}$")
CODE_PART = re.compile(r"^[A-Za-z0-9._~+/%=-]+$")
LINE_WRAP = re.compile(r"&\r?\n[ \t]*(?=[\w-]+=)")
CALLBACK_ORIGINS = frozenset(
    {"https://platform.claude.com", "https://console.anthropic.com"}
)
# The hosts Claude's own magic link and consent pages live on.
LINK_HOSTS = frozenset(
    {"claude.ai", "claude.com", "platform.claude.com", "console.anthropic.com"}
)
CONTROL = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")
EMAIL = re.compile(r"[^\s@\x00-\x1f\x7f]+@[^\s@\x00-\x1f\x7f]+\.[^\s@\x00-\x1f\x7f]+")
MAIL_LINK = re.compile(
    r"https://claude\.ai/magic-link#[A-Za-z0-9._~+/=-]{16,1024}"
    r"(?::[A-Za-z0-9._~+/=-]{16,1024})?"
)
PAGE_CODE = re.compile(r"[0-9]{6}")
PAGE_REFERENCE = re.compile(r"[A-Za-z0-9._~+/=-]{20,}#[A-Za-z0-9._~+/=-]{20,}")
URL_TAIL = 4096
# The magic-link page can show a one-time verification code that has to be
# typed back on the page that sent the mail ("Use verification code to
# continue ... Enter this verification code where you first tried to sign in").
VERIFICATION_PAGE = re.compile(
    r"use verification code|verification code to continue|"
    r"enter this verification code|where you first tried to sign in",
    re.IGNORECASE,
)
VERIFICATION_CODE = re.compile(r"(?m)^\s*(\d{6})\s*$")


def verification_code(text):
    """The 6-digit code a magic-link page shows, or "" when there is none."""
    if not isinstance(text, str) or not VERIFICATION_PAGE.search(text):
        return ""
    found = VERIFICATION_CODE.findall(text)
    return found[0] if len(found) == 1 else ""


def _host(parsed):
    """`host[:port]`, with the default port and the case normalized."""
    host = parsed.hostname
    if not host:
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    return host if port in (None, 443) else f"{host}:{port}"


def valid_auth_url(candidate):
    if not candidate or CONTROL.search(candidate) or '"' in candidate:
        return False
    if "<" in candidate or ">" in candidate or "'" in candidate:
        return False
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return False
    if parsed.scheme != "https" or "@" in parsed.netloc or parsed.fragment:
        return False
    host = _host(parsed)
    allowed = (host == "claude.com" and parsed.path == "/cai/oauth/authorize") or (
        host in ("claude.ai", "platform.claude.com")
        and parsed.path == "/oauth/authorize"
    )
    if not allowed:
        return False
    params = parse_qs(parsed.query, keep_blank_values=True)
    if "state" in params:
        return len(params["state"]) == 1 and bool(
            CODE_PART.fullmatch(params["state"][0])
        )
    # Claude Code 2.1 prints a single opaque token instead of `state`.
    first = parsed.query.split("&")[0]
    return "=" not in first and SHORT_AUTH_TOKEN.fullmatch(first) is not None


def login_auth_url(raw="", complete=True):
    """The authorize URL the login prints, as login-terminal.ts reads it."""
    text = LINE_WRAP.sub("&", raw)
    osc = ""
    for match in OSC8_LINK.finditer(text):
        candidate = match.group(1)
        if valid_auth_url(candidate):
            osc = candidate
    if osc:
        return osc
    plain = LINE_WRAP.sub("&", ANSI_CSI.sub("", text))
    url = ""
    for match in AUTH_URL.finditer(plain):
        # A read boundary is not a URL boundary. Wait for the next chunk.
        if not complete and match.end() == len(plain):
            continue
        candidate = re.sub(r"[)\]}>.,]+$", "", match.group(0))
        if not valid_auth_url(candidate):
            continue
        url = candidate
    return url


def capture_login_auth_url(previous="", chunk=""):
    """Bound the output held while a wrapped authorize URL is still arriving."""
    text = previous + chunk
    return login_auth_url(text, False), text[-URL_TAIL:]


def login_auth_code(raw=""):
    """Normalize a pasted `code#state` or callback link, as login-terminal.ts does."""
    text = raw.strip() if isinstance(raw, str) else ""
    if text[:8].lower() == "https://":
        if CONTROL.search(text):
            return ""
        try:
            parsed = urlsplit(text)
            origin = "https://" + _host(parsed)
        except ValueError:
            return ""
        if (
            parsed.scheme != "https"
            or origin not in CALLBACK_ORIGINS
            or parsed.path != "/oauth/code/callback"
            or "@" in parsed.netloc
            or parsed.fragment
        ):
            return ""
        params = parse_qs(parsed.query, keep_blank_values=True)
        if (
            "error" in params
            or len(params.get("code", [])) != 1
            or len(params.get("state", [])) != 1
        ):
            return ""
        code, state = params["code"][0], params["state"][0]
    else:
        parts = text.split("#")
        if len(parts) != 2:
            return ""
        code, state = parts
    if not code or not state:
        return ""
    if not CODE_PART.fullmatch(code) or not CODE_PART.fullmatch(state):
        return ""
    return f"{code}#{state}"


def auth_state(url):
    """The `state` an authorize URL was started with (to match a pasted callback)."""
    if not isinstance(url, str) or not url:
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    found = parse_qs(parsed.query).get("state") or []
    return found[0] if len(found) == 1 else ""


def valid_email(value):
    """The one thing the owner types by hand. Only an address, never a header."""
    return (
        isinstance(value, str)
        and 3 <= len(value) <= 320
        and not CONTROL.search(value)
        and value.isascii()
        and not value.startswith("-")
        and not any(c in value for c in "<>\"'\\")
        and not value.split("@")[-1].startswith(".")
        and EMAIL.fullmatch(value) is not None
    )


def valid_mail_link(candidate):
    """Only Claude's fragment-based sign-in links, with no redirect parameters."""
    return isinstance(candidate, str) and MAIL_LINK.fullmatch(candidate) is not None


def classify_paste(raw):
    """What the owner pasted: a CLI code, a mail link, or a page code.

    `code` is the `code#state` the CLI itself consumes (also read out of a
    callback link). `link` is something the guest browser must open. `page` is
    a verification code the login page itself asks for.
    """
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return "", ""
    code = login_auth_code(text)
    if code:
        return "code", code
    if valid_mail_link(text):
        return "link", text
    if PAGE_CODE.fullmatch(text) and any(c.isdigit() for c in text):
        return "page", text
    return "", ""


def page_reference(text):
    """The `code#state` a consent page displays, if it shows one."""
    if not isinstance(text, str):
        return ""
    found = PAGE_REFERENCE.findall(text)
    if not found:
        return ""
    for candidate in sorted(found, key=len, reverse=True):
        code = login_auth_code(candidate)
        if code:
            return code
    return ""


def guest_lang(env=None, default="en-US"):
    """The browser's UI language, taken from the guest's own locale."""
    raw = (env if env is not None else os.environ).get("LC_ALL") or (
        env if env is not None else os.environ
    ).get("LANG", "")
    tag = raw.split(".", 1)[0].strip().replace("_", "-")
    if not tag or tag in ("C", "POSIX"):
        return default
    return tag if re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", tag) else default


def guest_timezone(env=None):
    """The guest's own timezone, so the browser never has a different one."""
    source = env if env is not None else os.environ
    zone = source.get("TZ", "").strip()
    if not zone:
        with contextlib.suppress(OSError):
            zone = Path("/etc/timezone").read_text(encoding="utf8").strip()
    return zone if re.fullmatch(r"[A-Za-z0-9_+/-]{1,64}", zone or "") else "UTC"


# -- loopback HTTP bridge over the slot's exit ------------------------------


def _recv_exact(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise OSError("Connection closed")
        data += chunk
    return data


def read_head(sock, limit=65536):
    """Read one HTTP message head without consuming the body."""
    data = b""
    while b"\r\n\r\n" not in data:
        if len(data) > limit:
            raise OSError("Header too large")
        chunk = sock.recv(4096)
        if not chunk:
            raise OSError("Connection closed")
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    return head + b"\r\n\r\n", rest


def split_authority(value):
    """`host:port` -> (host, port), refusing anything that is not one."""
    host, _, port = value.rpartition(":")
    if not host or not port.isdigit():
        raise OSError("Invalid authority")
    number = int(port)
    if not 0 < number < 65536:
        raise OSError("Invalid port")
    return host.strip("[]"), number


def pump(a, b):
    """Copy both ways until either side closes. An idle tunnel stays open."""
    peers = {a: b, b: a}
    try:
        while True:
            readable, _, _ = select.select(list(peers), [], [], 120)
            for sock in readable:
                data = sock.recv(65536)
                if not data:
                    return
                peers[sock].sendall(data)
    except OSError:
        return


class ProxyBridge:
    """A loopback HTTPS tunnel that forwards through the slot's bound exit.

    Chromium is handed `--proxy-server=http://127.0.0.1:<port>` and never sees
    the exit credential. Both SOCKS5 (with authentication, remote DNS) and an
    HTTP upstream are dialled here.
    """

    def __init__(self, upstream, timeout=20):
        # An unbound slot can connect to allowlisted HTTPS endpoints directly.
        # A malformed or failing binding can never fall back to that path.
        parsed = urlsplit("http://localhost" if upstream is None else upstream)
        self.bound = upstream is not None
        if parsed.scheme not in ("socks5h", "socks5", "http"):
            raise ValueError("Unsupported proxy scheme")
        if (
            not parsed.hostname
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
            or parsed.port == 0
        ):
            raise ValueError("Missing proxy host")
        self.scheme = parsed.scheme
        self.host = parsed.hostname
        self.port = parsed.port or (1080 if parsed.scheme.startswith("socks") else 80)
        self.username = unquote(parsed.username or "")
        self.password = unquote(parsed.password or "")
        self.timeout = timeout
        self.listener = None
        self.address = None
        self.stopping = threading.Event()
        self.limit = threading.BoundedSemaphore(48)
        self.clients = set()
        self.lock = threading.Lock()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.address[1]}"

    def start(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(64)
        listener.settimeout(0.5)
        self.listener = listener
        self.address = listener.getsockname()
        threading.Thread(
            target=self._serve, name="slot-login-bridge", daemon=True
        ).start()
        return self

    def close(self):
        self.stopping.set()
        with self.lock:
            for client in self.clients:
                with contextlib.suppress(OSError):
                    client.shutdown(socket.SHUT_RDWR)
        if self.listener is not None:
            with contextlib.suppress(OSError):
                self.listener.close()
            self.listener = None

    def _serve(self):
        listener = self.listener
        while listener is not None and not self.stopping.is_set():
            try:
                client, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self.lock:
                if self.stopping.is_set() or not self.limit.acquire(blocking=False):
                    client.close()
                    continue
                self.clients.add(client)
            threading.Thread(target=self._client, args=(client,), daemon=True).start()

    # -- one client ----------------------------------------------------
    def _client(self, client):
        upstream = None
        try:
            client.settimeout(self.timeout * 3)
            head, rest = read_head(client)
            line = head.split(b"\r\n", 1)[0].decode("latin1")
            method, _, target = line.partition(" ")
            target = target.rpartition(" ")[0] or target
            if method != "CONNECT":
                raise OSError("HTTPS only")
            host, port = split_authority(target)
            if port != 443 or host not in BROWSER_HOSTS or target != f"{host}:443":
                raise OSError("Origin not supported")
            upstream, pending = self._dial(host, port)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if pending:
                client.sendall(pending)
            if rest:
                upstream.sendall(rest)
            pump(client, upstream)
        except (OSError, ValueError, OverflowError):
            with contextlib.suppress(OSError):
                client.sendall(
                    b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n"
                    b"Connection: close\r\n\r\n"
                )
        finally:
            with self.lock:
                self.clients.discard(client)
                self.limit.release()
            for sock in (client, upstream):
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.close()

    def _dial(self, host, port):
        if not self.bound:
            return socket.create_connection((host, port), timeout=self.timeout), b""
        if self.scheme.startswith("socks"):
            return self._socks(host, port), b""
        return self._tunnel(host, port)

    def _direct(self):
        """A connection to the upstream proxy itself."""
        return socket.create_connection((self.host, self.port), timeout=self.timeout)

    def _socks(self, host, port):
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        try:
            methods = b"\x00"
            if self.username or self.password:
                methods += b"\x02"
            sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
            greeting = _recv_exact(sock, 2)
            if greeting[0] != 5:
                raise OSError("Not a SOCKS5 proxy")
            if greeting[1] == 2:
                user = self.username.encode("utf8")
                secret = self.password.encode("utf8")
                sock.sendall(
                    b"\x01" + bytes([len(user)]) + user + bytes([len(secret)]) + secret
                )
                if _recv_exact(sock, 2)[1] != 0:
                    raise OSError("SOCKS5 authentication refused")
            elif greeting[1] != 0:
                raise OSError("SOCKS5 method refused")
            name = host.encode("idna")
            # Address type 3: the exit resolves the name, as socks5h promises.
            sock.sendall(
                b"\x05\x01\x00\x03"
                + bytes([len(name)])
                + name
                + struct.pack(">H", port)
            )
            reply = _recv_exact(sock, 4)
            if reply[0] != 5 or reply[1] != 0:
                raise OSError("SOCKS5 connect refused")
            if reply[3] == 1:
                _recv_exact(sock, 6)
            elif reply[3] == 3:
                _recv_exact(sock, _recv_exact(sock, 1)[0] + 2)
            elif reply[3] == 4:
                _recv_exact(sock, 18)
            return sock
        except BaseException:
            sock.close()
            raise

    def _tunnel(self, host, port):
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        try:
            head = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            if self.username or self.password:
                token = base64.b64encode(
                    f"{self.username}:{self.password}".encode("utf8")
                ).decode("ascii")
                head += f"Proxy-Authorization: Basic {token}\r\n"
            sock.sendall(head.encode("latin1") + b"\r\n")
            reply, rest = read_head(sock)
            status = reply.split(b"\r\n", 1)[0]
            if b" 200" not in status:
                raise OSError("HTTP proxy refused CONNECT")
            return sock, rest
        except BaseException:
            sock.close()
            raise


def stop_process(process, wait=3):
    if process is None:
        return
    if process.poll() is None:
        # Each child has its own session, so its helpers go with it.
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=wait)


# Exact HTTPS destinations. No generic proxy, websocket listener, or remote
# debug port. Consent and challenges are for the owner on the provider's site.
BROWSER_HOSTS = LINK_HOSTS | {
    "api.anthropic.com",
    "static.claude.ai",
    "assets.claude.ai",
    "www.claude.com",
    "cdn.claude.ai",
    "challenges.cloudflare.com",
}
CHROMIUM = "/usr/bin/chromium"
BROWSER_WAIT = 40
POLL_INTERVAL = 0.35


class LoginError(Exception):
    """An internal step failed. Do not reflect the exception to the panel."""


class RegionUnavailable(LoginError):
    """The provider explicitly declined service in this guest's region."""


# Chromium's control pipe uses child fds 3 and 4. Avoid a Python preexec_fn
# in the multithreaded gateway. Duplicating both first also handles fd 3/4
# already in use by the caller. No authentication data in argv or environment.
_EXEC = """
import fcntl, os, sys
fds = [fcntl.fcntl(int(fd), fcntl.F_DUPFD_CLOEXEC, 5) for fd in sys.argv[1:3]]
for fd in sys.argv[1:3]:
    os.close(int(fd))
os.dup2(fds[0], 3, inheritable=True)
os.dup2(fds[1], 4, inheritable=True)
os.execv(sys.argv[3], sys.argv[3:])
"""


class Chromium:
    """A disposable incognito context controlled over two anonymous pipes."""

    def __init__(self, root, proxy, lang, tz, executable=CHROMIUM):
        self.pending = bytearray()
        self.sequence = 0
        self.lock = threading.Lock()
        self.closed = False
        self.context = None
        args = [
            executable,
            "--headless",
            "--remote-debugging-pipe",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-quic",
            "--no-pings",
            "--disable-dev-shm-usage",
            "--disable-extensions",
            "--disable-features=Translate,MediaRouter,OptimizationHints",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--proxy-bypass-list=<-loopback>",
            f"--proxy-server={proxy}",
            f"--user-data-dir={root}/profile",
            f"--lang={lang}",
            "about:blank",
        ]
        env = {
            "HOME": root,
            "TMPDIR": root,
            "XDG_RUNTIME_DIR": root,
            "XDG_CONFIG_HOME": root,
            "XDG_CACHE_HOME": root,
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "TZ": tz,
        }
        child_rx, self.tx = os.pipe()
        self.rx, child_tx = os.pipe()
        try:
            self.process = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    _EXEC,
                    str(child_rx),
                    str(child_tx),
                    *args,
                ],
                pass_fds=(child_rx, child_tx),
                env=env,
                cwd=root,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except BaseException:
            os.close(self.tx)
            os.close(self.rx)
            raise
        finally:
            os.close(child_rx)
            os.close(child_tx)

    def close(self):
        stop_process(self.process)
        with self.lock:
            if not self.closed:
                self.closed = True
                os.close(self.tx)
                os.close(self.rx)
                self.pending.clear()

    def _write(self, request, deadline):
        data = json.dumps(request).encode() + b"\0"
        os.set_blocking(self.tx, False)
        while data:
            if not select.select(
                [], [self.tx], [], max(0, deadline - time.monotonic())
            )[1]:
                raise LoginError()
            data = data[os.write(self.tx, data) :]

    def _receive(self, deadline):
        while time.monotonic() < deadline:
            end = self.pending.find(0)
            if end < 0:
                if not select.select(
                    [self.rx], [], [], max(0, deadline - time.monotonic())
                )[0]:
                    break
                block = os.read(self.rx, 65536)
                if not block or len(self.pending) + len(block) > 2**20:
                    raise LoginError()
                self.pending.extend(block)
                continue
            result = json.loads(self.pending[:end])
            del self.pending[: end + 1]
            return result
        raise LoginError()

    def call(self, method, session=None, *, timeout=8, **params):
        """One bounded, serialized request. Never record events or error text."""
        with self.lock:
            if self.closed or self.process.poll() is not None:
                raise LoginError()
            self.sequence += 1
            request = {"id": self.sequence, "method": method, "params": params}
            if session is not None:
                request["sessionId"] = session
            deadline = time.monotonic() + timeout
            self._write(request, deadline)
            while time.monotonic() < deadline:
                result = self._receive(deadline)
                if result.get("id") != self.sequence:
                    continue
                if "error" in result or "result" not in result:
                    raise LoginError()
                return result["result"]
        raise LoginError()

    def tab(self):
        if self.context is None:
            self.context = self.call(
                "Target.createBrowserContext", disposeOnDetach=True
            )["browserContextId"]
            self.call(
                "Browser.setDownloadBehavior",
                behavior="deny",
                browserContextId=self.context,
            )
        target = self.call(
            "Target.createTarget", url="about:blank", browserContextId=self.context
        )["targetId"]
        return self.call("Target.attachToTarget", targetId=target, flatten=True)[
            "sessionId"
        ]

    def navigate(self, tab, url):
        result = self.call("Page.navigate", tab, url=url, timeout=20)
        if result.get("errorText") or result.get("isDownload"):
            raise LoginError()

    def evaluate(self, tab, expression):
        result = self.call(
            "Runtime.evaluate", tab, expression=expression, returnByValue=True
        )
        if "exceptionDetails" in result:
            raise LoginError()
        return result["result"].get("value")


def browser_root():
    # Linux guests use a private tmpfs. Never persist cookies beside CLI data.
    return tempfile.TemporaryDirectory(prefix="orbit-signin-", dir="/dev/shm")


_probe_lock = threading.Lock()
_probed = None
_retry_after = 0.0
_probing = False


def _probe():
    global _probed, _retry_after, _probing
    ok = False
    try:
        with browser_root() as root:
            with contextlib.closing(
                Chromium(root, "http://127.0.0.1:1", "en-US", "UTC")
            ) as cli:
                ok = sandboxed(cli)
    except Exception:
        ok = False
    finally:
        with _probe_lock:
            _probed = ok
            _retry_after = time.monotonic() + 60
            _probing = False


def browser_capability():
    """Manual sign-in never waits for a browser probe. Retry transient failures."""
    global _probing
    if sys.platform != "linux" or os.geteuid() == 0 or not os.access(CHROMIUM, os.X_OK):
        return False, False
    with _probe_lock:
        if not _probed and not _probing and time.monotonic() >= _retry_after:
            _probing = True
            threading.Thread(
                target=_probe, name="slot-sandbox-check", daemon=True
            ).start()
        return _probed is True, _probing


def browser_available():
    return browser_capability()[0]


def sandbox_status_ok(text):
    # Current Debian lists "Layer 1 Sandbox: Namespace"; older releases
    # present separate Namespace/SUID flags. Require renderer seccomp in both.
    if not isinstance(text, str) or not re.search(
        r"Seccomp-BPF sandbox\s+Yes\b", text, re.I
    ):
        return False
    if re.search(r"Layer 1 Sandbox\s+(?:Namespace|SUID)\b", text, re.I):
        return all(
            re.search(rf"{name} namespaces\s+Yes\b", text, re.I)
            for name in ("PID", "Network")
        )
    return bool(re.search(r"(?:Namespace|SUID) Sandbox\s+Yes\b", text, re.I))


def sandboxed(cli):
    tab = cli.tab()
    cli.navigate(tab, "chrome://sandbox/")
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        text = cli.evaluate(tab, "document.body?.innerText || ''")
        if sandbox_status_ok(text):
            return True
        time.sleep(0.15)
    return False


# Each action validates the page *in the same JS evaluation* as the action.
# A cross-origin redirect between polls cannot receive an email or code.
# No raw page text, input values, storage, or screenshots leave Chromium.
_FORM = r"""
(action, value) => {
  if (location.href === 'about:blank') return 'loading';
  if (location.protocol !== 'https:' || location.username || location.password ||
      location.port || !['claude.ai', 'claude.com', 'platform.claude.com',
      'console.anthropic.com'].includes(location.hostname)) return 'stop';
  if (!document.body) return 'loading';
  const path = location.pathname;
  if (location.hostname === 'claude.com' &&
      /^\/(?:[a-z]{2}(?:-[a-z]{2})?\/)?(?:app-unavailable-in-region|unsupported-country)\/?$/i.test(path))
    return 'region';
  if (path === '/oauth/code/callback' &&
      ['platform.claude.com','console.anthropic.com'].includes(location.hostname))
    return {callback: location.href};
  const text = document.body.innerText.slice(0, 6000).replace(/\s+/g, ' ');
  const shown = el => {
    const box = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    return box.width > 2 && box.height > 2 && style.display !== 'none' &&
      style.visibility !== 'hidden' && style.opacity !== '0' && !el.disabled;
  };
  const label = el => (el.innerText || el.value || '').trim().replace(/\s+/g,' ');
  const controls = [...document.querySelectorAll('button,input[type="submit"],[role="button"]')].filter(shown);
  if (/verify (that )?you('re| are) (a )?human|captcha|two[- ](factor|step)|multi[- ]factor|authenticator app|security key|use a passkey|身份验证器|人机验证|双重验证|安全密钥/i.test(text) ||
      document.querySelector('input[type="password"]') ||
      controls.some(el => /^(authorize|authorise|allow|approve|grant access|accept|consent|授权|允许|同意)( |$)/i.test(label(el)))) return 'owner';
  if (/from=logout(?:&|$)/i.test(location.search) ||
      /link (?:has )?expired|link is invalid|invalid (?:link|code)|too many attempts|try again later|链接已过期|请稍后再试/i.test(text)) return 'stop';
  if (!/^\/(?:login|sign-in|magic-link|verify-email|cai\/login|oauth\/authorize)?\/?$/.test(path))
    return 'loading';
  const mail = /check your (?:e-?mail|inbox)|sent (?:you |a |an )?(?:an? )?(?:e-?mail|sign[- ]in link|login link)|(?:code|link) (?:we )?sent to (?:your )?(?:e-?mail|inbox)|resend (?:email|link)|查看(?:你的|您的)?邮箱|查收邮件|检查邮箱|邮件已发送/i.test(text);
  const fields = [...document.querySelectorAll('input')].filter(shown);
  const hint = el => [el.name, el.placeholder, el.id, el.autocomplete, el.getAttribute('aria-label')].join(' ');
  const emails = fields.filter(el => el.type === 'email' ||
      (el.type === 'text' && /e-?mail|邮箱/i.test(hint(el))));
  const codes = fields.filter(el => ['text','tel','number'].includes(el.type) &&
      /one-time-code|verification|otp|code|验证码/i.test(hint(el)));
  const singles = fields.filter(el => el.maxLength === 1 && ['text','tel','number'].includes(el.type));
  const codeStep = /enter (?:your |the )?(?:verification )?code|输入验证码/i.test(text);
  if (!mail && (codeStep || codes.length || singles.length === 6)) return 'owner';
  if (action === 'inspect') {
    if (mail) return 'mail';
    return emails.length === 1 ? 'email' : 'loading';
  }
  const email = action.startsWith('email');
  const inputs = email ? emails : singles.length === 6 ? singles : codes;
  if ((!email && !mail) || (inputs.length !== 1 && (email || inputs.length !== 6))) return 'loading';
  const form = inputs[0].form;
  const actionUrl = form ? new URL(form.action || location.href, location.href) : location;
  if (actionUrl.origin !== location.origin || (form && form.target && form.target !== '_self')) return 'stop';
  if (inputs.some(el => el.form !== form) || (form && form.querySelector('[formaction],[formtarget]'))) return 'stop';
  if (action.endsWith('Fill')) {
    const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    for (const [i, el] of inputs.entries()) {
      el.focus();
      set.call(el, inputs.length === 1 ? value : value[i]);
      el.dispatchEvent(new Event('input',{bubbles:true}));
      el.dispatchEvent(new Event('change',{bubbles:true}));
    }
    return 'filled';
  }
  if (inputs.map(el => el.value).join('') !== value) return 'loading';
  const words = email ?
    /^(continue with e-?mail|send (?:me )?(?:a )?(?:sign[- ]in link|login link|code)|continue|next|sign in|log in|使用邮箱继续|继续|下一步|登录|发送登录链接)$/i :
    /^(continue|verify|verify code|submit|sign in|log in|继续|验证|提交|登录)$/i;
  const choices = controls.filter(el => words.test(label(el)) &&
    (!form || form.contains(el)) && !el.hasAttribute('formaction'));
  if (choices.length !== 1) return 'loading';
  choices[0].click();
  return 'submitted';
}
"""


class BrowserSession:
    """One request, one private context. Keep the initiating tab alive."""

    def __init__(self, *, proxy_url=None):
        self.proxy_url = proxy_url
        self.resources = contextlib.ExitStack()
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.client = None
        self.original = None
        self.mail_tab = None

    def launch(self):
        with self.lock:
            if self.stopped.is_set() or not browser_available():
                raise LoginError()
            root = self.resources.enter_context(browser_root())
            bridge = self.resources.enter_context(
                contextlib.closing(ProxyBridge(self.proxy_url).start())
            )
            self.client = self.resources.enter_context(
                contextlib.closing(
                    Chromium(root, bridge.url, guest_lang(), guest_timezone())
                )
            )
        self.original = self.client.tab()

    def close(self):
        self.stopped.set()
        with self.lock:
            self.resources.close()

    def _action(self, tab, action="inspect", value=""):
        if self.stopped.is_set():
            raise LoginError()
        expression = f"({_FORM})({json.dumps(action)},{json.dumps(value)})"
        result = self.client.evaluate(tab, expression)
        if result == "region":
            raise RegionUnavailable()
        if result in ("owner", "stop"):
            raise LoginError()
        return result

    def start(self, url, email):
        if not valid_auth_url(url) or not valid_email(email):
            raise LoginError()
        self.launch()
        self.client.navigate(self.original, url)
        deadline = time.monotonic() + BROWSER_WAIT
        step = "emailFill"
        while time.monotonic() < deadline and not self.stopped.wait(POLL_INTERVAL):
            state = self._action(self.original)
            if state == "mail" and step != "emailFill":
                return
            if state != "email" or step == "sent":
                continue
            changed = self._action(self.original, step, email)
            if changed == "filled":
                step = "emailSubmit"
            elif changed == "submitted":
                # Even if the provider is slow, never request a second email.
                step = "sent"
        raise LoginError()

    def apply(self, kind, value):
        if self._action(self.original) != "mail":
            raise LoginError()
        if kind == "link" and valid_mail_link(value):
            self.mail_tab = self.client.tab()
            self.client.navigate(self.mail_tab, value)
            return
        if kind == "page" and PAGE_CODE.fullmatch(value):
            if self._action(self.original, "codeFill", value) != "filled":
                raise LoginError()
            if (
                not self.stopped.wait(POLL_INTERVAL)
                and self._action(self.original) == "mail"
            ):
                self._action(self.original, "codeSubmit", value)
            return
        raise LoginError()

    def wait_for_code(self, deadline):
        while time.monotonic() < deadline and not self.stopped.wait(POLL_INTERVAL):
            for tab in (self.original, self.mail_tab):
                if tab is None:
                    continue
                item = self._action(tab)
                if isinstance(item, dict):
                    code = login_auth_code(item.get("callback"))
                    if code:
                        return code
                    raise LoginError()
        raise LoginError()
