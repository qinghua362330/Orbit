"""Single-owner HTTPS transport for a local Claude Code timing probe.

All *_ms fields are monotonic milliseconds. DNS, TCP, TLS, encode (including
input checks and optional gzip) and write are individual durations. flushed,
client_headers, first_chunk and end are offsets from stream() entry, including
callbacks. flushed means the local socket accepted the request, not a remote
ACK. first_chunk is a body byte, not necessarily a model token. request_bytes
and sent_bytes exclude HTTP framing. Server and edge clocks overlap these
measurements and must not be added to them.
"""

import gzip
import http.client
import ipaddress
import json
import re
import select
import socket
import ssl
from time import perf_counter_ns
from urllib.parse import urlsplit

from client_key import valid_key

_CATALOG_LIMIT = 512 * 1024
_DECIMAL = r"[0-9]{1,9}(?:\.[0-9]{1,6})?"
# Never include arbitrary response-supplied labels in the benchmark report.
_METRIC = re.compile(
    r"(orbit-(?:policy|egress|reserve|worker|queue|body|admission|ingress))"
    rf"\s*;\s*dur=({_DECIMAL})",
    re.ASCII | re.I,
)
_EDGE = re.compile(rf"(request|upstream|connect)_s=({_DECIMAL})")
_CLIENT_FIELDS = {
    "user-agent": r"claude-cli/[0-9]+\.[0-9]+\.[0-9]+ \([a-zA-Z, _-]{1,80}\)",
    "anthropic-version": r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
    "anthropic-beta": r"[a-zA-Z0-9._-]+(?:, *[a-zA-Z0-9._-]+)*",
    "x-claude-code-session-id": r"[A-Za-z0-9._:@+-]{1,128}",
    "x-app": r"cli",
}
_REPLY_FIELDS = {
    "content-type": r'(?:application/json|text/event-stream)(?:; *charset="?utf-8"?)?',
    "x-request-id": r"req_[0-9a-f]{32}",
    "x-orbit-history": r"new|warm|resumed|imported|tool",
    "x-session-id": r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
    "retry-after": r"[0-9]{1,10}",
    "x-should-retry": r"true|false",
}


def _endpoint(url):
    # Validate before urlsplit can silently strip tabs or leading controls.
    if not isinstance(url, str) or not re.fullmatch(r"https://[!-~]{1,2048}", url):
        raise ValueError
    parts = urlsplit(url)
    host, port = parts.hostname, parts.port
    if not host or len(host) > 253 or port == 0 or any(c in url for c in "%?#@\\"):
        raise ValueError
    if ":" in host:
        ipaddress.IPv6Address(host)
        authority = f"[{host}]"
    else:
        if any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        ):
            raise ValueError
        if re.fullmatch(r"[0-9.]+", host):
            ipaddress.IPv4Address(host)
        authority = host
    if port is not None:
        authority += f":{port}"
    prefix = parts.path.removesuffix("/")
    if (
        parts.netloc.lower() != authority
        or not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)*", prefix)
        or any(segment.lower() in (".", "..", "v1") for segment in prefix.split("/"))
    ):
        raise ValueError
    return host, port or 443, prefix


def _request_headers(headers, key):
    safe = {}
    for name, value in headers.items():
        if not isinstance(name, str):
            raise ValueError("Invalid Claude Code header")
        name = name.lower()
        if name not in _CLIENT_FIELDS:
            continue
        if (
            name in safe
            or not isinstance(value, str)
            or len(value) > 4096
            or key in value
            or re.search(r"(?:^|, *)sk-(?:vm|ant)-", value, re.I)
            or not re.fullmatch(_CLIENT_FIELDS[name], value)
        ):
            raise ValueError("Invalid Claude Code header")
        safe[name] = value
    safe.setdefault("anthropic-version", "2023-06-01")
    safe["content-type"] = "application/json"
    safe["x-api-key"] = key
    return safe


def _metrics(headers, name, pattern):
    # Drop descriptions, other vendors' metrics and ambiguous duplicate names.
    result, seen = {}, set()
    for line in headers.get_all(name, []):
        if len(line) > 4096 or '"' in line:
            continue
        for part in line.split(","):
            match = pattern.fullmatch(part.strip())
            if match:
                key = match[1].lower()
                if key in seen:
                    result.pop(key, None)
                else:
                    result[key] = match[2]
                    seen.add(key)
    return result


def _reply_fields(headers, *, status=None):
    fields = {}
    for name, pattern in _REPLY_FIELDS.items():
        values = headers.get_all(name, [])
        if len(values) == 1 and re.fullmatch(pattern, values[0], re.ASCII | re.I):
            fields[name] = values[0]
    # A conflict before dispatch has a diagnostic ID but no usage receipt.
    # Never accept that namespace on a successful or retryable response.
    if status in (409, 410) and fields.get("x-should-retry") == "false":
        ids = headers.get_all("x-request-id", [])
        if len(ids) == 1 and re.fullmatch(r"pre_[0-9a-f]{32}", ids[0]):
            fields["x-request-id"] = ids[0]
    server = _metrics(headers, "server-timing", _METRIC)
    edge = _metrics(headers, "x-orbit-edge-timing", _EDGE)
    if server:
        fields["server-timing"] = ", ".join(f"{k};dur={v}" for k, v in server.items())
    if edge:
        fields["x-orbit-edge-timing"] = ", ".join(f"{k}_s={v}" for k, v in edge.items())
    return (
        fields,
        {k: float(v) for k, v in server.items()},
        {k + "_ms": round(float(v) * 1000, 3) for k, v in edge.items()},
    )


def _reusable(sock):
    if sock is None:
        return False
    try:
        if sock.pending():
            return False
        readable, _, errors = select.select([sock], [], [sock], 0)
        if errors or not readable:
            return not errors
        # A TLS 1.3 session ticket may make the socket readable immediately
        # after preconnect. Let TLS consume it without waiting for app data.
        timeout = sock.gettimeout()
        try:
            sock.setblocking(False)
            sock.recv(1)
            return False  # EOF or unsolicited response bytes.
        except ssl.SSLWantReadError:
            return True
        finally:
            sock.settimeout(timeout)
    except (OSError, ValueError):
        return False


def _ms(start, end):
    return round((end - start) / 1_000_000, 3)


class OrbitTransport:
    """One serial connection. No proxy discovery, redirects or POST retries."""

    def __init__(self, base_url, api_key, *, timeout=100):
        if (
            not valid_key(api_key)
            or type(timeout) not in (int, float)
            or not 0 < timeout < float("inf")
        ):
            raise ValueError("Invalid Orbit key or timeout")
        try:
            host, port, self._prefix = _endpoint(base_url)
        except ValueError:
            raise ValueError("Expected an HTTPS Orbit root without /v1") from None
        # Preserve system trust and hostname checks. Do not opt into TLS key
        # logging through a developer's ambient SSLKEYLOGFILE environment.
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self._tls.load_default_certs()
        self._tls.set_alpn_protocols(["http/1.1"])
        self._conn = http.client.HTTPSConnection(
            host, port, timeout=timeout, context=self._tls
        )
        self._conn.auto_open = False
        self._conn.set_debuglevel(0)
        self._key = api_key

    def close(self):
        self._conn.close()

    def preconnect(self):
        """Connect if needed, without sending any HTTP request."""
        if _reusable(self._conn.sock):
            return {"reused_tls": True, "dns_ms": 0, "tcp_ms": 0, "tls_ms": 0}
        self.close()
        try:
            return self._connect()
        except OSError:
            self.close()
        raise RuntimeError("Orbit HTTPS connection failed")

    def _connect(self):
        conn = self._conn
        start = perf_counter_ns()
        addresses = socket.getaddrinfo(conn.host, conn.port, type=socket.SOCK_STREAM)
        resolved = perf_counter_ns()
        # Try alternate DNS addresses only before writing any request.
        for family, kind, proto, _, address in addresses:
            remaining = conn.timeout - (perf_counter_ns() - start) / 1e9
            if remaining <= 0:
                raise TimeoutError
            try:
                sock = socket.socket(family, kind, proto)
            except OSError:
                continue
            with sock:
                try:
                    sock.settimeout(remaining)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    sock.connect(address)
                except OSError:
                    continue
                connected = perf_counter_ns()
                remaining = conn.timeout - (connected - start) / 1e9
                if remaining <= 0:
                    raise TimeoutError
                sock.settimeout(remaining)
                conn.sock = self._tls.wrap_socket(sock, server_hostname=conn.host)
                secured = perf_counter_ns()
                conn.sock.settimeout(conn.timeout)
            return {
                "reused_tls": False,
                "dns_ms": _ms(start, resolved),
                "tcp_ms": _ms(resolved, connected),
                "tls_ms": _ms(connected, secured),
            }
        raise ConnectionError

    def warm_catalog(self):
        """Explicit GET only. Consume and validate at most 512 KiB on this connection."""
        started = perf_counter_ns()
        return self._exchange(started, _request_headers({}, self._key), None, "", 0)

    def stream(
        self,
        body: bytes,
        headers: dict,
        on_headers,
        on_chunk,
        *,
        compress=True,
        query="",
    ):
        """Send one POST. Non-200 replies yield sanitized headers and no chunks."""
        started = perf_counter_ns()
        if (
            not isinstance(body, bytes)
            or not isinstance(headers, dict)
            or not callable(on_headers)
            or not callable(on_chunk)
            or query not in ("", "beta=true")
        ):
            raise ValueError("Invalid Messages request")
        safe = _request_headers(headers, self._key)
        size = len(body)
        if compress and size > 32 * 1024:
            smaller = gzip.compress(body, compresslevel=1, mtime=0)
            if len(smaller) < size:
                body = smaller
                safe["content-encoding"] = "gzip"
        return self._exchange(started, safe, body, query, size, on_headers, on_chunk)

    def _exchange(
        self, start, headers, body, query, size, on_headers=None, on_chunk=None
    ):
        stats = {
            "encode_ms": _ms(start, perf_counter_ns()),
            "request_bytes": size,
            "sent_bytes": len(body) if body is not None else 0,
            "first_chunk_ms": None,
        }
        stats.update(self.preconnect())
        catalog = body is None
        target = self._prefix + ("/v1/models" if catalog else "/v1/messages")
        if query:
            target += "?" + query
        complete = False
        try:
            writing = perf_counter_ns()
            self._conn.request("GET" if catalog else "POST", target, body, headers)
            flushed = perf_counter_ns()
            stats["write_ms"] = _ms(writing, flushed)
            stats["flushed_ms"] = _ms(start, flushed)
            with self._conn.getresponse() as reply:
                stats["client_headers_ms"] = _ms(start, perf_counter_ns())
                stats["status"] = reply.status
                fields, stats["server"], stats["edge"] = _reply_fields(
                    reply.headers, status=reply.status
                )
                if reply.status == 200:
                    self._check_framing(reply)
                if not catalog:
                    on_headers(reply.status, fields)
                if reply.status == 200:
                    self._read(reply, start, stats, None if catalog else on_chunk)
                    complete = True
                elif catalog:
                    raise ValueError
            stats["end_ms"] = _ms(start, perf_counter_ns())
            return stats
        except Exception:
            # http.client errors and callbacks can contain headers or partial
            # body data. Never chain the original exception to a public error.
            pass
        finally:
            if not complete:
                self.close()
        raise RuntimeError(
            "Orbit catalog check failed" if catalog else "Orbit stream interrupted"
        )

    @staticmethod
    def _check_framing(reply):
        lengths = reply.headers.get_all("content-length", [])
        encodings = reply.headers.get_all("transfer-encoding", [])
        if (
            (
                lengths
                and (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,19}", lengths[0]))
            )
            or (encodings and (len(encodings) != 1 or lengths or not reply.chunked))
            or reply.headers.get_all("content-encoding", []) not in ([], ["identity"])
        ):
            raise ValueError

    @staticmethod
    def _read(reply, start, stats, on_chunk):
        catalog = on_chunk is None
        data = bytearray()
        if catalog and (reply.length or 0) > _CATALOG_LIMIT:
            raise ValueError
        while chunk := reply.read1(min(65536, _CATALOG_LIMIT + 1 - len(data))):
            if stats["first_chunk_ms"] is None:
                stats["first_chunk_ms"] = _ms(start, perf_counter_ns())
            if catalog:
                data.extend(chunk)
                if len(data) > _CATALOG_LIMIT:
                    raise ValueError
            else:
                on_chunk(chunk)
        if reply.length or (reply.chunked and reply.chunk_left is not None):
            raise ValueError
        if catalog and not isinstance(json.loads(data).get("data"), list):
            raise ValueError
