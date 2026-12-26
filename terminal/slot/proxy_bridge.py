"""Slot-private CONNECT tunnels. Never terminate TLS or fall back to a direct exit."""

import base64
import contextlib
import select
import socket
import struct
import threading
from urllib.parse import unquote, urlsplit

# The hosts Claude's own magic link and consent pages live on.
LINK_HOSTS = frozenset(
    {"claude.ai", "claude.com", "platform.claude.com", "console.anthropic.com"}
)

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

    allowed_hosts = BROWSER_HOSTS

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
            target=self._serve, name="slot-connect-bridge", daemon=True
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
                self.listener.shutdown(socket.SHUT_RDWR)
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
            if port != 443 or host not in self.allowed_hosts or target != f"{host}:443":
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
                if _recv_exact(sock, 2) != b"\x01\x00":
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
            if reply[:3] != b"\x05\x00\x00":
                raise OSError("SOCKS5 connect refused")
            if reply[3] == 1:
                _recv_exact(sock, 6)
            elif reply[3] == 3:
                _recv_exact(sock, _recv_exact(sock, 1)[0] + 2)
            elif reply[3] == 4:
                _recv_exact(sock, 18)
            else:
                raise OSError("Invalid SOCKS5 address type")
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
            if status.split()[:2] not in ([b"HTTP/1.0", b"200"], [b"HTTP/1.1", b"200"]):
                raise OSError("HTTP proxy refused CONNECT")
            return sock, rest
        except BaseException:
            sock.close()
            raise


class _CLIProxy(ProxyBridge):
    # The embedded browser still uses the narrower ProxyBridge policy.
    # Its exact destinations must also work through the outer KVM tunnel.
    allowed_hosts = BROWSER_HOSTS | {
        "mcp-proxy.anthropic.com",
        "bridge.claudeusercontent.com",
        "code.claude.com",
        "downloads.claude.ai",
        "sso.claude.com",
    }


@contextlib.contextmanager
def cli_proxy(upstream, *, kvm=False):
    """Expose SOCKS as HTTP CONNECT for the lifetime of the native slot.

    The owner lives outside the interactive CLI, which replaces itself on
    exec. QEMU user networking maps 10.0.2.2 to this slot wrapper's loopback.
    No port is published and the destination name is resolved by SOCKS.
    """
    if upstream is None or (
        isinstance(upstream, str) and upstream.startswith("http://")
    ):
        yield upstream
        return
    if not isinstance(upstream, str) or not upstream.startswith(
        ("socks5://", "socks5h://")
    ):
        raise ValueError("Unsupported proxy binding")
    with contextlib.closing(_CLIProxy(upstream)) as bridge:
        bridge.start()
        yield f"http://10.0.2.2:{bridge.address[1]}" if kvm else bridge.url
