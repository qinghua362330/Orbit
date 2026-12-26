"""Slot guest Claude Code login: the CLI link, the pasted code#state, the credential.

The login runs where Claude Code itself runs: this guest, this HOME, the slot's
bound exit proxy. The owner supplies the account email; the official
`claude auth login --email` prints an authorize URL and waits. The owner opens
that link themselves (in any browser), completes the sign-in and pastes the
`code#state` (or the callback link) back; it is written straight to the waiting
CLI's stdin, and the CLI writes the credential into this guest's `~/.claude`.

No browser runs in the guest: the module keeps the exit bridge and the
DevTools session only as helpers an operator may use elsewhere, not on this
path.

Nothing here logs or returns the email, the pasted link or the code. A state
reply carries only the phase, the authorize URL the owner may also open by
hand, and the CLI's own login verdict.
"""

import base64
import contextlib
import hashlib
import http.client
import json
import os
import re
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from official import CLI_PATH, IntegrityError
from proxyenv import env as proxy_env
from proxyenv import read as read_proxy
from runtime import Failure

# A generated authorize link stays usable for ten minutes. The CLI keeps no
# wall clock of its own, so the owner may still finish a slow mail round trip.
LOGIN_TTL = 1800
# The CLI prints the authorize URL immediately. Never hold a panel request for it.
LOGIN_URL_WAIT = 25
# The browser opens before the code arrives, so this only bounds the background
# step: launch Chromium, load the page, fill and submit the email.
BROWSER_START_WAIT = 30
EMAIL_SUBMIT_WAIT = 25
# How long the page may take to reach the mail-link / code step after submit.
AWAITING_PAGE_WAIT = 40
# The browser polls the consent page for the OAuth callback after a paste.
BROWSER_CODE_WAIT = 60
# After the code is handed to the CLI it exchanges it and writes the credential.
LOGIN_CODE_WAIT = 60
# How long POST /v1/login/code holds the connection before returning "verifying".
SUBMIT_WAIT = 20
LOGIN_STATUS_TIMEOUT = 15
# Reuse the CLI's own verdict this long while the login page is open.
STATUS_TTL = 5

IDLE = "idle"
STARTING = "starting"
AWAITING = "awaiting_code"
VERIFYING = "verifying"
DONE = "done"
ERROR = "error"

UNSUPPORTED = "此槽的镜像不支持浏览器登录。"
FALLBACK = "也可以点「打开授权页」在浏览器里自行完成授权，再把回调链接或授权码粘贴回来。"

HINT_STARTING = "正在槽内生成 Claude 授权链接…"
HINT_AWAITING = "请打开授权链接完成登录，把 Claude 给出的 code#state 粘贴回来提交。"
HINT_VERIFYING = "正在把授权码交给槽内 Claude Code，并写入登录凭证…"
HINT_DONE = "已完成 Claude 登录，凭证保存在槽内的 guest HOME。"
HINT_FALLBACK = "未能在槽内浏览器里继续。" + FALLBACK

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
PAGE_CODE = re.compile(r"^[A-Za-z0-9._~-]{4,64}$")
PAGE_REFERENCE = re.compile(
    r"[A-Za-z0-9._~+/=-]{20,}#[A-Za-z0-9._~+/=-]{20,}"
)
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
    return found[0] if found else ""

# native_login_launch env: a full sign-in link, no browser, no API-key mode.
LOGIN_ENV = {
    "KIN_AUTH_LOGIN": "1",
    "BROWSER": "true",
    "CLAUDE_CODE_FULL_SIGN_IN_LINK": "1",
    "CLAUDE_CODE_USE_BEDROCK": "0",
    "CLAUDE_CODE_USE_VERTEX": "0",
    "CLAUDE_CODE_USE_FOUNDRY": "0",
}
LOGIN_CLEARED = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
)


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
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return False
    host = _host(parsed)
    allowed = (
        (host == "claude.com" and parsed.path == "/cai/oauth/authorize")
        or (
            host in ("claude.ai", "platform.claude.com")
            and parsed.path == "/oauth/authorize"
        )
    )
    if not allowed:
        return False
    params = parse_qs(parsed.query, keep_blank_values=True)
    if params.get("state", [""])[0]:
        return True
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
            or parsed.username
            or parsed.password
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
        and "<" not in value
        and ">" not in value
        and EMAIL.fullmatch(value) is not None
    )


def valid_mail_link(candidate):
    """A magic link or consent page on one of Claude's own https hosts."""
    if not isinstance(candidate, str) or len(candidate) > URL_TAIL:
        return False
    if CONTROL.search(candidate) or '"' in candidate or "'" in candidate:
        return False
    if "<" in candidate or ">" in candidate:
        return False
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return False
    host = _host(parsed)
    return host in LINK_HOSTS and parsed.path.startswith("/")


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
    """A loopback HTTP proxy that forwards through the slot's bound exit.

    Chromium is handed `--proxy-server=http://127.0.0.1:<port>` and never sees
    the exit credential. Both SOCKS5 (with authentication, remote DNS) and an
    HTTP upstream are dialled here.
    """

    def __init__(self, upstream, timeout=20):
        parsed = urlsplit(upstream)
        if parsed.scheme not in ("socks5h", "socks5", "http"):
            raise ValueError("Unsupported proxy scheme")
        if not parsed.hostname:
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
        threading.Thread(target=self._serve, name="slot-login-bridge", daemon=True).start()
        return self

    def close(self):
        self.stopping.set()
        if self.listener is not None:
            with contextlib.suppress(OSError):
                self.listener.close()
            self.listener = None

    def _serve(self):
        while not self.stopping.is_set():
            try:
                client, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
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
            if method.upper() == "CONNECT":
                host, port = split_authority(target)
                upstream, pending = self._dial(host, port)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if pending:
                    client.sendall(pending)
            else:
                parsed = urlsplit(target)
                if parsed.scheme != "http" or not parsed.hostname:
                    raise OSError("Only proxy requests are accepted")
                host = parsed.hostname
                port = parsed.port or 80
                origin = parsed.path or "/"
                if parsed.query:
                    origin += "?" + parsed.query
                if self.scheme.startswith("socks"):
                    # The exit resolves the name; the request stays origin-form.
                    upstream, pending = self._socks(host, port), b""
                    request = _rewrite(head, line, origin, absolute=False)
                else:
                    # An HTTP exit takes the absolute URI, credentials in-band.
                    upstream, pending = self._direct(), b""
                    request = _rewrite(head, line, origin, absolute=True, bridge=self)
                upstream.sendall(request + rest + pending)
            pump(client, upstream)
        except OSError:
            with contextlib.suppress(OSError):
                client.sendall(
                    b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n"
                    b"Connection: close\r\n\r\n"
                )
        finally:
            for sock in (client, upstream):
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.close()

    def _dial(self, host, port):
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
                    b"\x01"
                    + bytes([len(user)])
                    + user
                    + bytes([len(secret)])
                    + secret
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


def _rewrite(head, line, origin, *, absolute, bridge=None):
    """An origin-form request for a SOCKS exit, or the proxied form."""
    first, _, rest = head.partition(b"\r\n")
    version = line.rpartition(" ")[2]
    method = line.partition(" ")[0]
    if absolute:
        # An HTTP exit accepts the absolute URI as-is; add its credential.
        if bridge is not None and (bridge.username or bridge.password):
            token = base64.b64encode(
                f"{bridge.username}:{bridge.password}".encode("utf8")
            ).decode("ascii")
            extra = f"Proxy-Authorization: Basic {token}\r\n".encode("latin1")
            return first + b"\r\n" + extra + rest
        return head
    return f"{method} {origin} {version}\r\n".encode("latin1") + rest


# -- a minimal DevTools protocol client -------------------------------------


def ws_frame(payload, opcode=0x1, mask=None):
    """One masked client frame, per RFC 6455."""
    data = payload.encode("utf8") if isinstance(payload, str) else payload
    first = 0x80 | (opcode & 0x0F)
    size = len(data)
    if size < 126:
        head = bytes([first, 0x80 | size])
    elif size < 1 << 16:
        head = bytes([first, 0x80 | 126]) + struct.pack(">H", size)
    else:
        head = bytes([first, 0x80 | 127]) + struct.pack(">Q", size)
    key = mask if mask is not None else os.urandom(4)
    body = bytes(byte ^ key[i % 4] for i, byte in enumerate(data))
    return head + key + body


def ws_parse(buffer):
    """Pull one frame out of a buffer. None while it is still incomplete."""
    if len(buffer) < 2:
        return None
    first, second = buffer[0], buffer[1]
    size = second & 0x7F
    offset = 2
    if size == 126:
        if len(buffer) < 4:
            return None
        size = struct.unpack(">H", buffer[2:4])[0]
        offset = 4
    elif size == 127:
        if len(buffer) < 10:
            return None
        size = struct.unpack(">Q", buffer[2:10])[0]
        offset = 10
    key = b""
    if second & 0x80:
        if len(buffer) < offset + 4:
            return None
        key = buffer[offset : offset + 4]
        offset += 4
    if len(buffer) < offset + size:
        return None
    data = buffer[offset : offset + size]
    if key:
        data = bytes(byte ^ key[i % 4] for i, byte in enumerate(data))
    return (first & 0x80) != 0, first & 0x0F, data, buffer[offset + size :]


class WebSocket:
    """The loopback-only WebSocket a DevTools endpoint speaks."""

    def __init__(self, sock, buffer=b""):
        self.sock = sock
        self.buffer = buffer
        self.lock = threading.Lock()
        self.closed = False

    @classmethod
    def connect(cls, url, timeout=20):
        parsed = urlsplit(url)
        if parsed.hostname != "127.0.0.1" or not parsed.port:
            raise OSError("DevTools must stay on loopback")
        sock = socket.create_connection((parsed.hostname, parsed.port), timeout=timeout)
        try:
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            head = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{parsed.port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(head.encode("latin1"))
            reply, rest = read_head(sock)
            if b" 101" not in reply.split(b"\r\n", 1)[0]:
                raise OSError("DevTools refused the upgrade")
            digest = hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
            ).digest()
            expected = base64.b64encode(digest)
            if expected not in reply:
                raise OSError("DevTools handshake mismatch")
            return cls(sock, rest)
        except BaseException:
            sock.close()
            raise

    def send(self, text):
        with self.lock:
            self.sock.sendall(ws_frame(text))

    def recv(self):
        """One text message, "" while idle, or None once the endpoint closed."""
        message = b""
        while True:
            frame = ws_parse(self.buffer)
            if frame is None:
                try:
                    chunk = self.sock.recv(65536)
                except socket.timeout:
                    # Nothing yet. The caller's own deadline decides.
                    return ""
                except OSError:
                    return None
                if not chunk:
                    return None
                self.buffer = (self.buffer + chunk)[-8 * 1024 * 1024 :]
                continue
            final, opcode, data, self.buffer = frame
            if opcode == 0x8:
                self.closed = True
                return None
            if opcode == 0x9:
                with contextlib.suppress(OSError):
                    self.sock.sendall(ws_frame(data, opcode=0xA))
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2, 0x0):
                message += data
                if final:
                    return message.decode("utf8", "replace")

    def close(self):
        self.closed = True
        with contextlib.suppress(OSError):
            self.sock.sendall(ws_frame(b"", opcode=0x8))
        with contextlib.suppress(OSError):
            self.sock.close()


class DevTools:
    """One page target of the guest Chromium."""

    def __init__(self, port, timeout=30):
        self.port = port
        self.timeout = timeout
        self.socket = None
        self.next_id = 0
        self.lock = threading.Lock()

    def connect(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/json/list")
            response = conn.getresponse()
            data = json.loads(response.read(2_000_000).decode("utf8", "replace"))
        finally:
            conn.close()
        target = next(
            (
                item
                for item in (data if isinstance(data, list) else [])
                if isinstance(item, dict)
                and item.get("type") == "page"
                and isinstance(item.get("webSocketDebuggerUrl"), str)
            ),
            None,
        )
        if target is None:
            raise OSError("No page target")
        self.socket = WebSocket.connect(target["webSocketDebuggerUrl"], self.timeout)
        return self

    def call(self, method, **params):
        with self.lock:
            self.next_id += 1
            wanted = self.next_id
            self.socket.send(
                json.dumps({"id": wanted, "method": method, "params": params})
            )
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                raw = self.socket.recv()
                if raw is None:
                    raise OSError("DevTools closed")
                if not raw:
                    continue
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("id") == wanted:
                    if "error" in message:
                        raise OSError(str(message["error"])[:200])
                    return message.get("result") or {}
        raise OSError("DevTools timeout")

    def evaluate(self, expression):
        result = self.call(
            "Runtime.evaluate",
            expression=expression,
            returnByValue=True,
            awaitPromise=True,
            userGesture=True,
        )
        if result.get("exceptionDetails"):
            raise OSError("Page script failed")
        return (result.get("result") or {}).get("value")

    def navigate(self, url):
        result = self.call("Page.navigate", url=url)
        if result.get("errorText"):
            raise OSError("Navigation failed")

    def screenshot(self):
        """One PNG of what the guest browser shows (for the operator's preview)."""
        result = self.call("Page.captureScreenshot", format="png")
        data = result.get("data")
        if not isinstance(data, str):
            raise OSError("DevTools screenshot failed")
        return base64.b64decode(data, validate=True)

    def press_enter(self):
        for kind in ("keyDown", "keyUp"):
            self.call(
                "Input.dispatchKeyEvent",
                type=kind,
                key="Enter",
                code="Enter",
                windowsVirtualKeyCode=13,
                nativeVirtualKeyCode=13,
                **({"text": "\r"} if kind == "keyDown" else {}),
            )

    def close(self):
        if self.socket is not None:
            self.socket.close()
            self.socket = None


# -- the page scripts -------------------------------------------------------

_JS = r"""
const shown = (el) => {
  if (!el || el.disabled) return false;
  const rect = el.getBoundingClientRect();
  const style = getComputedStyle(el);
  return rect.width > 1 && rect.height > 1 && style.visibility !== 'hidden' &&
    style.display !== 'none' && style.opacity !== '0';
};
const hintOf = (el) => [
  el.getAttribute('placeholder'), el.getAttribute('aria-label'),
  el.getAttribute('autocomplete'), el.getAttribute('name'), el.id,
  el.getAttribute('inputmode'),
].filter(Boolean).join(' ').toLowerCase();
const typeOf = (el) => (el.getAttribute('type') || 'text').toLowerCase();
const textOf = (el) => ((el.innerText || el.value || '') + '')
  .trim().replace(/\s+/g, ' ').slice(0, 80);
const clickable = () => [
  ...document.querySelectorAll('button, [role=button], input[type=submit], a'),
].filter(shown);
const fields = () => [...document.querySelectorAll('input, textarea')].filter(shown);
const fill = (el, value) => {
  el.focus();
  const proto = el.tagName.toLowerCase() === 'textarea'
    ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
};
"""

_SUBMIT_WORDS = (
    r"/^(continue|next|log ?in|sign ?in|send|submit|verify|confirm|"
    r"continue with e-?mail|继续|下一步|登录|发送|提交|验证|确定)/i"
)
# "Continue with Google" / "Continue with SSO" are other sign-in methods: the
# email field we just filled belongs to the email button, not to those.
_SUBMIT_NOT = r"/(google|apple|sso|saml|github|microsoft|okta|facebook|passkey|""magic link)/i"
_AUTHORIZE_WORDS = (
    r"/(authorize|authorise|allow|approve|grant|accept|consent|"
    r"授权|允许|同意)/i"
)
_DENY_WORDS = r"/(cancel|deny|reject|sign ?out|log ?out|取消|拒绝|退出)/i"


def _page_script():
    return (
        "(() => {"
        + _JS
        + r"""
  const values = [...document.querySelectorAll('input, textarea')]
    .filter((el) => el.value).map((el) => el.value);
  return JSON.stringify({
    url: location.href,
    title: document.title,
    text: [((document.body && document.body.innerText) || '').slice(0, 3000),
      values.join('\n')].join('\n'),
    fields: fields().map((el) => typeOf(el) + ' ' + hintOf(el)).slice(0, 12),
    buttons: clickable().map(textOf).filter(Boolean).slice(0, 24),
  });
})()"""
    )


def _email_script(email):
    return (
        "(() => {"
        + _JS
        + r"""
  const value = """
        + json.dumps(email)
        + r""";
  let pick = null, best = -1000;
  for (const el of fields()) {
    const hint = hintOf(el), type = typeOf(el);
    let score = 5;
    if (type === 'email') score = 100;
    else if (/e-?mail|邮箱|邮件/.test(hint)) score = 80;
    if (/code|otp|one-time|验证码|pin/.test(hint) || type === 'number') score = -80;
    if (/password|search|hidden/.test(hint) || ['password', 'hidden', 'search', 'checkbox', 'radio'].includes(type)) score = -200;
    if (score > best) { best = score; pick = el; }
  }
  if (!pick || best < 1) return 'absent';
  fill(pick, value);
  return 'filled';
})()"""
    )


def _code_script(code):
    return (
        "(() => {"
        + _JS
        + r"""
  const value = """
        + json.dumps(code)
        + r""";
  const all = fields();
  const singles = all.filter((el) => el.getAttribute('maxlength') === '1' || el.size === 1);
  if (singles.length >= 4 && singles.length <= 10 && !/[^0-9A-Za-z]/.test(value)) {
    for (let i = 0; i < singles.length; i += 1) fill(singles[i], value[i] || '');
    return 'filled';
  }
  let pick = null, best = -1000;
  for (const el of all) {
    const hint = hintOf(el), type = typeOf(el);
    let score = 0;
    if (/code|otp|one-time|verification|验证码|pin/.test(hint)) score = 90;
    if (type === 'number' || type === 'tel') score = Math.max(score, 60);
    if (/e-?mail|邮箱/.test(hint) || type === 'email') score -= 200;
    if (/password|search|hidden/.test(hint) || ['password', 'hidden', 'search', 'checkbox', 'radio'].includes(type)) score -= 400;
    if (el.value) score -= 20;
    if (score > best) { best = score; pick = el; }
  }
  if (!pick || best < 10) return 'absent';
  fill(pick, value);
  return 'filled';
})()"""
    )


def _code_field_script():
    return (
        "(() => {"
        + _JS
        + r"""
  for (const el of fields()) {
    const hint = hintOf(el), type = typeOf(el);
    if (['password', 'search', 'hidden', 'checkbox', 'radio'].includes(type)) continue;
    if (/code|otp|one-time|verification|验证码|pin/.test(hint)) return 'yes';
    if (type === 'number' || type === 'tel') return 'yes';
    if (el.getAttribute('maxlength') === '1' || el.size === 1) return 'yes';
  }
  return 'no';
})()"""
    )


def _click_script(words, deny=None):
    """Click the button whose text matches; a button that ignores `.click()`
    (a pointer-events overlay, a form that only listens to a real pointer
    press) gets pressed a second way: a bubbling MouseEvent pair on the same
    element, then its nearest <button>/<form> parent."""
    deny_check = f"!{deny}.test(textOf(el)) && " if deny else ""
    return (
        "(() => {"
        + _JS
        + f"  const want = {words};"
        + r"""
  const nodes = clickable();
  const pick = nodes.find((el) => """
        + deny_check
        + r"""want.test(textOf(el))) || nodes.find((el) => typeOf(el) === 'submit');
  if (!pick) return 'none';
  try { pick.click(); } catch (e) {}
  const fire = (el) => {
    for (const name of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
      const Ctor = name.startsWith('pointer') && typeof PointerEvent === 'function' ? PointerEvent : MouseEvent;
      el.dispatchEvent(new Ctor(name, {bubbles: true, cancelable: true, view: window}));
    }
  };
  fire(pick);
  const holder = pick.closest('button, form, [role=button]');
  if (holder && holder !== pick) fire(holder);
  if (pick.tagName === 'BUTTON' || pick.type === 'submit') {
    const form = pick.form || pick.closest('form');
    if (form) {
      if (typeof form.requestSubmit === 'function') {
        try { form.requestSubmit(pick); } catch (e) {}
      } else {
        try { form.submit(); } catch (e) {}
      }
    }
  }
  return 'clicked';
})()"""
    )


# -- the guest's own browser ------------------------------------------------

CHROMIUM_NAMES = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable")
MARKER = "orbit-login-browser"
AWAITING_TEXT = re.compile(
    r"check your (?:e-?mail|inbox)|we (?:sent|emailed)|sent .{0,40}(?:e-?mail|link|code)"
    r"|查看.{0,6}(?:邮箱|邮件)|已发送|发送了.{0,6}(?:验证码|链接)|邮件",
    re.IGNORECASE,
)
SCREEN = "1280x900x24"


class LoginError(Exception):
    """One browser step the owner has to know about, in their own language."""


class BrowserStep(LoginError):
    """A browser step failed while the CLI is still waiting for its code.

    The authorize URL stays usable: the owner may open it by hand and paste the
    callback link or the authorization code into the same login.
    """


def find_chromium():
    for name in CHROMIUM_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return None


def find_xvfb():
    return shutil.which("Xvfb")


def browser_available():
    return find_chromium() is not None and find_xvfb() is not None


def free_display():
    for number in range(90, 140):
        if not os.path.exists(f"/tmp/.X{number}-lock"):
            return f":{number}"
    return ":99"


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def kill_marked(marker):
    """Kill this user's leftover processes whose command line carries `marker`."""
    if not os.path.isdir("/proc"):
        return
    mine = os.getpid()
    needle = marker.encode()
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == mine:
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as stream:
                line = stream.read(8192)
            owner = os.stat(f"/proc/{entry}").st_uid
        except OSError:
            continue
        if needle not in line or owner != os.getuid():
            continue
        with contextlib.suppress(OSError):
            os.kill(int(entry), signal.SIGKILL)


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


class BrowserSession:
    """This guest's Chromium: headed under Xvfb, through the slot's exit."""

    def __init__(self, home, *, proxy_url=None, lang="en-US", tz="UTC"):
        self.home = Path(home)
        self.profile = self.home / ".config" / MARKER
        self.proxy_url = proxy_url
        self.lang = lang
        self.tz = tz
        self.bridge = None
        self.display = ""
        self.xvfb = None
        self.process = None
        self.devtools = None
        self.closed = False
        self.authorize_url = ""
        self.login_email = ""

    # -- lifecycle -----------------------------------------------------
    def launch(self):
        chromium = find_chromium()
        xvfb = find_xvfb()
        if not chromium or not xvfb:
            raise LoginError(UNSUPPORTED)
        try:
            return self._launch(chromium, xvfb)
        except BaseException:
            # A half-started browser must never hold the display or the profile.
            self.close()
            raise

    def _launch(self, chromium, xvfb):
        self.profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A browser left behind by an abandoned attempt holds the profile lock.
        kill_marked(MARKER)
        self.display = free_display()
        env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "TZ": self.tz,
            "DISPLAY": self.display,
        }
        self.xvfb = subprocess.Popen(
            [
                xvfb,
                self.display,
                "-screen",
                "0",
                SCREEN,
                "-nolisten",
                "tcp",
                "-ac",
                "-noreset",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            close_fds=True,
            start_new_session=True,
        )
        socket_path = f"/tmp/.X11-unix/X{self.display[1:]}"
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if os.path.exists(socket_path) or self.xvfb.poll() is not None:
                break
            time.sleep(0.1)
        if self.xvfb.poll() is not None or not os.path.exists(socket_path):
            raise LoginError("槽内无法启动虚拟显示器（Xvfb）。")
        if self.proxy_url:
            with contextlib.suppress(ValueError):
                self.bridge = ProxyBridge(self.proxy_url).start()
        port = free_port()
        self.process = subprocess.Popen(
            [chromium, *self._args(port)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            close_fds=True,
            start_new_session=True,
        )
        deadline = time.monotonic() + BROWSER_START_WAIT
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise LoginError("槽内浏览器启动失败（Chromium 提前退出）。")
            try:
                self.devtools = DevTools(port).connect()
                break
            except (OSError, ValueError, http.client.HTTPException):
                self.devtools = None
                time.sleep(0.4)
        if self.devtools is None:
            raise LoginError("槽内浏览器没有开放调试端口。")
        return self

    def _args(self, port):
        args = []
        if self.bridge is not None:
            # The bridge is the only way out, and it dials the bound exit.
            args.append(f"--proxy-server={self.bridge.url}")
        args += [
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-default-apps",
            "--no-pings",
            "--metrics-recording-only",
            "--disable-features=Translate,MediaRouter,OptimizationHints",
            "--disable-blink-features=AutomationControlled",
            "--password-store=basic",
            "--use-mock-keychain",
            f"--user-data-dir={self.profile}",
            f"--remote-debugging-port={port}",
            f"--lang={self.lang}",
            "--window-size=1280,900",
            "--window-position=0,0",
            "about:blank",
        ]
        return args

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.devtools is not None:
            with contextlib.suppress(OSError):
                self.devtools.close()
            self.devtools = None
        stop_process(self.process)
        self.process = None
        stop_process(self.xvfb)
        self.xvfb = None
        if self.bridge is not None:
            self.bridge.close()
            self.bridge = None
        kill_marked(MARKER)

    # -- the flow ------------------------------------------------------
    def start(self, url, email):
        """Open the authorize page and submit the owner's email address."""
        self.authorize_url = url
        self.login_email = email
        self.launch()
        self._navigate(url)
        outcome = self._submit_email(email)
        if outcome == "absent":
            raise LoginError(
                "未能在 Claude 登录页找到邮箱输入框（" + self.describe() + "）。"
            )
        # The click alone is not proof: wait until the page actually offers
        # the mail-link / code step. Jumping on to `awaiting_code` too early
        # would look like the mail was sent when it never was.
        deadline = time.monotonic() + AWAITING_PAGE_WAIT
        resubmits = 0
        while time.monotonic() < deadline:
            if self._awaiting_page():
                return
            # The login page can bounce back (e.g. ...?from=logout) after a
            # magic link is consumed: the form is there again with the email
            # in it, so press its button once more instead of giving up.
            if resubmits < 2 and self._on_login_page():
                if self._resubmit_email(email):
                    resubmits += 1
            time.sleep(0.8)
        page = self.page()
        snippet = str(page.get("text") or "").strip().replace("\n", " ")[:200]
        raise LoginError(
            "提交邮箱后页面没有进入「查看邮件」步骤（" + self.describe() + "）：" + snippet
        )

    def apply(self, kind, value):
        """Open the magic link, or type the verification code, in this browser."""
        if self.devtools is None:
            raise LoginError("槽内浏览器已关闭，请重新填写邮箱开始登录。")
        if kind == "link":
            self._navigate(value)
            time.sleep(0.8)
            page = self.page()
            url = str(page.get("url") or "")
            text = str(page.get("text") or "")
            # The magic link can answer by bouncing back to the sign-in page
            # (claude.ai/login?email=...&from=logout&returnTo=...).  The email
            # is still on that page, so press its button again: the login
            # continues with the session the link just created.
            if "from=logout" in url or ("/login" in url and self.login_email):
                for _ in range(3):
                    if not self._resubmit_email(self.login_email):
                        break
                    time.sleep(0.8)
                    page = self.page()
                    url = str(page.get("url") or "")
                    text = str(page.get("text") or "")
                    if self._awaiting_page() or page_reference(text) or verification_code(text):
                        break
            return
        if kind == "page":
            filled = self.devtools.evaluate(_code_script(value))
            if filled != "filled":
                raise LoginError(
                    "登录页没有可以填写验证码的输入框（" + self.describe() + "）。"
                )
            time.sleep(0.3)
            if self.devtools.evaluate(_click_script(_SUBMIT_WORDS)) == "none":
                self.devtools.press_enter()
            return
        raise LoginError("无法识别的提交内容。")

    def wait_for_code(self, deadline):
        """Follow the consent step until platform.claude.com shows the code."""
        clicks = 0
        used_code = False
        while time.monotonic() < deadline and not self.closed:
            page = self.page()
            code = login_auth_code(page.get("url", ""))
            if code:
                return code
            code = page_reference(page.get("text", ""))
            if code:
                return code
            # A magic link may answer with a one-time code that belongs on the
            # page that sent the mail ("Use verification code to continue").
            if not used_code:
                one_time = verification_code(page.get("text", ""))
                if one_time and self._use_verification_code(one_time):
                    used_code = True
                    continue
            if clicks < 4 and self._authorize(page):
                self.devtools.evaluate(_click_script(_AUTHORIZE_WORDS, _DENY_WORDS))
                clicks += 1
            time.sleep(0.6)
        return ""

    def _use_verification_code(self, code):
        """Type the mail's one-time code on the authorize page that sent it."""
        if not self.authorize_url or self.devtools is None:
            return False
        try:
            self._navigate(self.authorize_url)
        except LoginError:
            return False
        filled = self.devtools.evaluate(_code_script(code))
        if filled != "filled":
            return False
        time.sleep(0.3)
        if self.devtools.evaluate(_click_script(_SUBMIT_WORDS)) == "none":
            self.devtools.press_enter()
        return True

    def describe(self):
        """What the owner would see, for an error that has to be actionable."""
        try:
            page = self.page()
        except (OSError, LoginError):
            return "页面不可用"
        title = page.get("title") or "无标题"
        return f"{title} · {page.get('url') or '未知地址'}"

    def screenshot(self):
        """PNG bytes of the browser's current view, or None when unavailable."""
        if self.devtools is None:
            return None
        try:
            return self.devtools.screenshot()
        except (OSError, ValueError):
            return None

    def diagnose(self):
        """A bounded description of the page for the operator (never a credential)."""
        try:
            page = self.page()
        except (OSError, LoginError):
            return None
        text = str(page.get("text") or "")[:1200]
        return {
            "title": str(page.get("title") or "")[:200],
            "url": str(page.get("url") or "")[:600],
            "fields": [str(x)[:80] for x in (page.get("fields") or [])][:12],
            "buttons": [str(x)[:80] for x in (page.get("buttons") or [])][:24],
            "text": text,
        }

    # -- page helpers --------------------------------------------------
    def _navigate(self, url, wait=25):
        if self.devtools is None:
            raise LoginError("槽内浏览器已关闭，请重新填写邮箱开始登录。")
        failure = ""
        try:
            self.devtools.navigate(url)
        except OSError:
            failure = "槽内浏览器无法打开该地址。"
        if not failure:
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                try:
                    if self.devtools.evaluate("document.readyState") == "complete":
                        return True
                except OSError:
                    pass
                time.sleep(0.3)
            failure = "槽内浏览器打开该地址超时。"
        raise LoginError(failure)

    def page(self):
        if self.devtools is None:
            raise LoginError("槽内浏览器已关闭，请重新填写邮箱开始登录。")
        raw = self.devtools.evaluate(_page_script())
        try:
            if isinstance(raw, str):
                return json.loads(raw)
        except ValueError:
            pass
        return {}

    def _code_field(self):
        with contextlib.suppress(OSError, LoginError):
            return self.devtools.evaluate(_code_field_script()) == "yes"
        return False

    def _authorize(self, page):
        """A consent page: something to authorise, and no login field left."""
        for button in page.get("buttons", []):
            if re.search(_AUTHORIZE_WORDS, button) and not re.search(
                _DENY_WORDS, button
            ):
                return True
        return False

    def _submit_email(self, email):
        """Fill the email and press its own button; wait for the mail step.

        A click on a freshly rendered React form can be swallowed while the
        page is still hydrating. The button stays there, the mail step never
        appears: so keep pressing until the page changes or the wait runs out.
        """
        deadline = time.monotonic() + EMAIL_SUBMIT_WAIT
        last = 0.0
        while time.monotonic() < deadline:
            with contextlib.suppress(OSError, LoginError):
                if self._awaiting_page():
                    return "submitted"
                if time.monotonic() - last >= 1.2:
                    if self.devtools.evaluate(_email_script(email)) == "filled":
                        time.sleep(0.4)
                        clicked = self.devtools.evaluate(
                            _click_script(_SUBMIT_WORDS, _SUBMIT_NOT)
                        )
                        if clicked == "none":
                            self.devtools.press_enter()
                        last = time.monotonic()
            time.sleep(0.6)
        # The field could not be filled, or the button never did anything:
        # report which of the two so the error text names the page.
        with contextlib.suppress(OSError, LoginError):
            if self.devtools.evaluate(_email_script(email)) == "filled":
                return "submitted"
        return "absent"

    def _awaiting_page(self):
        """True once the page really shows the mail-link / code step."""
        with contextlib.suppress(OSError, LoginError):
            page = self.page()
            if self._code_field() or AWAITING_TEXT.search(page.get("text", "")):
                return True
        return False

    def _on_login_page(self):
        """True while the page is still the email sign-in form (click may have been lost)."""
        with contextlib.suppress(OSError, LoginError):
            page = self.page()
            url = str(page.get("url") or "")
            text = str(page.get("text") or "")
            return "claude.ai/login" in url or "claude.com/login" in url or "Sign in or create an account" in text
        return False

    def _resubmit_email(self, email):
        """Fill + press the email button one more time on the login page."""
        try:
            if self.devtools.evaluate(_email_script(email)) != "filled":
                return False
            time.sleep(0.4)
            clicked = self.devtools.evaluate(_click_script(_SUBMIT_WORDS, _SUBMIT_NOT))
            if clicked == "none":
                self.devtools.press_enter()
            return True
        except OSError:
            return False


# -- the login of one guest HOME -------------------------------------------


class Login:
    """The single interactive Claude Code login of one guest HOME."""

    def __init__(self, official=None, home=None, command=None, sessions=None):
        self.official = official
        self.home = Path(home) if home is not None else Path.home()
        # A standalone development gateway (never a managed guest) may run an
        # explicitly named CLI instead of the pinned installation.
        self.command = list(command) if command else None
        # One browser session per login attempt. Tests and a guest with a
        # different browser supply their own.
        self.sessions = sessions
        self.lock = threading.RLock()
        self.phase = IDLE
        self.hint = ""
        self.message = ""
        self.url = ""
        self.process = None
        self.session = None
        self.pasted = False
        self.expires = 0.0
        self.proxy = None
        self._verdict = None

    # -- requests ------------------------------------------------------
    def start(self, email=""):
        """Start the official login; the owner pastes the code the CLI wants.

        No browser and no automated browsing: the authorize URL the CLI prints
        is the owner's to open, and the `code#state` they paste back goes
        straight to the CLI's stdin.  The email is optional: with it the
        authorize URL carries a login hint, without it the page asks for it.
        """
        email = email or ""
        if email and not valid_email(email):
            raise Failure(400, "请填写正确的邮箱地址。")
        env = self._login_env()
        with self.lock:
            self._release()
            self.phase = STARTING
            self.hint = HINT_STARTING
            self.message = ""
            self.expires = time.monotonic() + LOGIN_TTL
        try:
            process, url = self._spawn(env, email)
        except BaseException:
            self._fail("未能启动槽内的登录，请重新填写邮箱开始登录。")
            raise
        with self.lock:
            self.process = process
            self.url = url
            self.phase = AWAITING
            self.hint = HINT_AWAITING
        return self.state()

    def state(self):
        with self.lock:
            self._expire()
            active = self._alive()
            reply = {
                "state": self.phase,
                "active": active,
                "url": self.url if active else None,
            }
            if self.hint:
                reply["hint"] = self.hint
            if self.message:
                reply["message"] = self.message
            session = self.session
            phase = self.phase
        if session is not None and phase not in (IDLE, DONE):
            with contextlib.suppress(OSError, LoginError, ValueError):
                page = session.diagnose()
                if page is not None:
                    reply["page"] = page
        reply.update(self.status())
        return reply

    def submit(self, raw):
        """Take the callback link (or code#state) the owner pasted from the browser."""
        if not isinstance(raw, str) or len(raw) > 4096:
            raise Failure(400, "请粘贴 Claude 授权后的回调链接或 code#state。")
        kind, value = classify_paste(raw)
        if not kind:
            # The browser may show only the code part. Complete it with the
            # state this login's authorize URL was started with.
            text = raw.strip()
            state = auth_state(self.url)
            if state and len(text) >= 8 and CODE_PART.fullmatch(text):
                kind, value = "code", f"{text}#{state}"
        if not kind:
            raise Failure(400, "需要 Claude 授权后的回调链接，或完整的 code#state。")
        with self.lock:
            self._expire()
            if not self._alive():
                raise Failure(409, "登录已过期，请重新填写邮箱开始登录。")
            if self.pasted:
                raise Failure(409, "已经提交过一次授权码，请重新填写邮箱开始登录。")
            if self.phase == VERIFYING:
                raise Failure(409, "正在完成上一次提交，请稍等。")
            if kind != "code":
                raise Failure(400, "请粘贴 Claude 授权后给出的回调链接或 code#state。")
            expected = auth_state(self.url)
            given = value.split("#", 1)[1] if "#" in value else ""
            if expected and given != expected:
                raise Failure(
                    400,
                    "这个回调链接不属于当前这次登录（state 不一致），请重新生成授权链接后再试。",
                )
            self.phase = VERIFYING
            self.hint = HINT_VERIFYING
            self.message = ""
            done = threading.Event()
        threading.Thread(
            target=self._complete,
            args=(None, kind, value, done),
            name="slot-login-code",
            daemon=True,
        ).start()
        done.wait(SUBMIT_WAIT)
        return self.state()

    def close(self):
        with self.lock:
            self._release()
            self.phase = IDLE
            self.hint = ""
            self.message = ""

    # -- the flow ------------------------------------------------------
    def _open_browser(self, session, url, email):
        try:
            session.start(url, email)
        except LoginError as error:
            self._fail(str(error), keep_process=True)
        except Failure as error:
            self._fail(str(error), keep_process=True)
        except Exception:  # noqa: BLE001 - a browser crash is not a traceback leak
            self._fail("槽内浏览器未能打开登录页，请重新填写邮箱开始登录。", True)
        else:
            with self.lock:
                if self.phase == STARTING:
                    self.phase = AWAITING
                    self.hint = HINT_AWAITING

    def _complete(self, session, kind, value, done):
        try:
            if kind == "code":
                code = value
            else:
                try:
                    session.apply(kind, value)
                    code = session.wait_for_code(time.monotonic() + BROWSER_CODE_WAIT)
                except LoginError as error:
                    raise BrowserStep(str(error)) from None
                if not code:
                    raise BrowserStep(
                        "槽内浏览器没有取得授权码（" + session.describe() + "）。"
                    )
            self._write_code(code)
            process = self.process
            if self._wait_cli(process, LOGIN_CODE_WAIT) is None:
                raise LoginError("Claude Code 登录超时，请重新填写邮箱开始登录。")
            if self.process is not process:
                raise LoginError("登录已被重新开始。")
            self._verdict = None
            if not self.status().get("loggedIn"):
                raise LoginError("登录未生效，请重新填写邮箱开始登录。")
            with self.lock:
                self.phase = DONE
                self.hint = HINT_DONE
                self.message = ""
            self._release(keep_phase=True)
        except BrowserStep as error:
            self._fail(str(error), keep_process=True)
        except LoginError as error:
            self._fail(str(error))
        except (OSError, ValueError):
            self._fail("登录过程失败，请重新填写邮箱开始登录。")
        finally:
            done.set()

    def _write_code(self, code):
        process = self.process
        if (
            process is None
            or process.poll() is not None
            or process.stdin is None
            or self.pasted
        ):
            raise LoginError("Claude Code 登录进程已退出，请重新填写邮箱开始登录。")
        try:
            process.stdin.write((code + "\n").encode())
            process.stdin.flush()
        except OSError:
            raise LoginError(
                "无法把授权码交给 Claude Code，请重新填写邮箱开始登录。"
            ) from None
        self.pasted = True

    def _wait_cli(self, process, timeout):
        if process is None:
            return None
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def _fail(self, message, *, keep_process=False):
        with self.lock:
            self.phase = ERROR
            self.message = message
            self.hint = HINT_FALLBACK if keep_process else ""
            # keep_process means the owner may still finish by hand: keep the
            # browser alive so the page stays visible (diagnostics/screenshot).
            session = None if keep_process else self.session
            if not keep_process:
                self.session = None
        if session is not None:
            with contextlib.suppress(Exception):
                session.close()
        if not keep_process:
            with self.lock:
                process, self.process = self.process, None
                self.url = ""
                self.pasted = False
            stop_process(process)
            self._drop_streams(process)

    def _expire(self):
        if (
            self.phase in (STARTING, AWAITING, VERIFYING)
            and self.expires
            and time.monotonic() > self.expires
        ):
            self.phase = ERROR
            self.message = "登录已超时，请重新填写邮箱开始登录。"
            self.hint = ""
            self._release(keep_phase=True)

    # -- process management --------------------------------------------
    def _release(self, keep_phase=False):
        """Stop this attempt's processes. The phase stays unless told otherwise."""
        process, self.process = self.process, None
        session, self.session = self.session, None
        self.url = ""
        self.pasted = False
        self.expires = 0.0
        self._verdict = None
        stop_process(process)
        self._drop_streams(process)
        if session is not None:
            with contextlib.suppress(Exception):
                session.close()
        if not keep_phase:
            self.phase = IDLE
            self.hint = ""
            self.message = ""

    @staticmethod
    def _drop_streams(process):
        for stream in (getattr(process, "stdin", None), getattr(process, "stdout", None)):
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.close()

    def _alive(self):
        return self.process is not None and self.process.poll() is None


    def _new_session(self):
        if self.sessions is not None:
            return self.sessions()
        return BrowserSession(
            self.home,
            proxy_url=self.proxy,
            lang=guest_lang(),
            tz=guest_timezone(),
        )

    def _spawn(self, env, email=""):
        """Run the official login on pipes and read the authorize URL it prints."""
        args = ["auth", "login"] + (["--email", email] if email else [])
        with self._cli(args, env) as (argv, executable, fds):
            process = subprocess.Popen(
                argv,
                executable=executable,
                pass_fds=fds,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=str(self.home),
                env=env,
                close_fds=True,
                start_new_session=True,
            )
        url = ""
        held = ""
        deadline = time.monotonic() + LOGIN_URL_WAIT
        try:
            while time.monotonic() < deadline and not url:
                left = max(0.0, deadline - time.monotonic())
                ready, _, _ = select.select([process.stdout], [], [], min(0.4, left))
                if not ready:
                    if process.poll() is not None:
                        break
                    continue
                try:
                    chunk = os.read(process.stdout.fileno(), 8192)
                except OSError:
                    break
                if not chunk:
                    break
                text = chunk.decode("utf8", "replace")
                url, held = capture_login_auth_url("", held + text)
            if not url:
                url = login_auth_url(held, True)
        except BaseException:
            stop_process(process)
            self._drop_streams(process)
            raise
        if not url:
            stop_process(process)
            self._drop_streams(process)
            raise Failure(502, "官方客户端没有返回授权链接，请重新填写邮箱开始登录。")
        # Nothing the CLI prints afterwards is kept or logged.
        threading.Thread(
            target=self._drain, args=(process,), name="slot-login-drain", daemon=True
        ).start()
        return process, url

    @staticmethod
    def _drain(process):
        with contextlib.suppress(Exception):
            while True:
                chunk = os.read(process.stdout.fileno(), 4096)
                if not chunk:
                    break

    @contextlib.contextmanager
    def _cli(self, args, env):
        """argv, executable override and inherited fds for one CLI command."""
        if self.command is not None:
            yield [*self.command, *args], None, ()
            return
        if self.official is None:
            path = shutil.which("claude", path=env["PATH"])
            if not path:
                raise Failure(503, "未找到官方 claude 命令。")
            yield [path, *args], None, ()
            return
        try:
            handle = self.official.open()
        except IntegrityError:
            raise Failure(503, "Claude Code 原版校验失败，已阻止启动。") from None
        with handle:
            # The verified inode is executed through /proc/self/fd, as attach.py does.
            yield [str(CLI_PATH), *args], f"/proc/self/fd/{handle.fileno()}", (
                handle.fileno(),
            )

    def _base_env(self):
        env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "TERM": "xterm-256color",
            "COLORTERM": "truecolor",
            "LANG": "C.UTF-8",
            "DISABLE_AUTOUPDATER": "1",
        }
        try:
            # A bound slot must reach the sign-in page through its own exit.
            self.proxy = read_proxy(self.home)
        except ValueError:
            raise Failure(503, "出口代理配置无效，已拒绝启动登录。") from None
        return proxy_env(self.proxy, env)

    def _login_env(self):
        env = self._base_env()
        env.update(LOGIN_ENV)
        for name in LOGIN_CLEARED:
            env[name] = ""
        return env

    def status(self):
        """The CLI's own verdict for this guest HOME. Never a credential."""
        with self.lock:
            cached = self._verdict
            if cached is not None and time.monotonic() - cached[0] < STATUS_TTL:
                return dict(cached[1])
        verdict = self._cli_status()
        if verdict is None:
            verdict = self._file_status()
        verdict = verdict or {"loggedIn": False}
        with self.lock:
            self._verdict = (time.monotonic(), verdict)
        return dict(verdict)

    def _cli_status(self):
        env = self._base_env()
        try:
            with self._cli(["auth", "status", "--json"], env) as (argv, exe, fds):
                done = subprocess.run(
                    argv,
                    executable=exe,
                    pass_fds=fds,
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    cwd=str(self.home),
                    env=env,
                    timeout=LOGIN_STATUS_TIMEOUT,
                    check=False,
                )
        except (OSError, subprocess.SubprocessError, Failure, ValueError):
            return None
        if done.returncode != 0:
            return None
        try:
            report = json.loads(done.stdout.decode("utf8", "replace").strip())
        except ValueError:
            return None
        if not isinstance(report, dict) or not isinstance(report.get("loggedIn"), bool):
            return None
        verdict = {"loggedIn": report["loggedIn"]}
        email = report.get("email")
        if isinstance(email, str) and 0 < len(email) <= 320 and email.isprintable():
            verdict["email"] = email
        return verdict

    def _file_status(self):
        """Fallback for a CLI without `auth status`: the credential it wrote."""
        file = self.home / ".claude" / ".credentials.json"
        try:
            fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        try:
            with os.fdopen(fd, encoding="utf8") as stream:
                state = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(state.st_mode)
                    or state.st_uid != os.getuid()
                    or state.st_size > 65536
                ):
                    return None
                doc = json.load(stream)
        except (OSError, ValueError):
            return None
        oauth = doc.get("claudeAiOauth") if isinstance(doc, dict) else None
        if not isinstance(oauth, dict):
            return None
        if not (oauth.get("accessToken") and oauth.get("refreshToken")):
            return None
        return {"loggedIn": True}
