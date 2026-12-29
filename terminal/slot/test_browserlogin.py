"""In-guest browser login: URL reading, paste classification, the exit bridge.

The CLI is a stub and the browser is fake, so the whole flow is exercised
without a Chromium, an X server or a network. The samples mirror
web/src/lib/login-terminal.test.ts so the guest keeps the same reading of the
official CLI's output as the legacy panel.
"""

import http.client
import json
import secrets
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest import mock

from browserlogin import Login
from gateway import start_gateway
from proxy_bridge import cli_proxy
from proxyenv import apply as apply_proxy
from proxyenv import write as write_proxy
from runtime import Failure
from signin_browser import (
    ProxyBridge,
    RegionUnavailable,
    auth_state,
    capture_login_auth_url,
    classify_paste,
    guest_lang,
    guest_timezone,
    login_auth_code,
    login_auth_url,
    page_reference,
    sandbox_status_ok,
    valid_email,
    valid_mail_link,
    verification_code,
)

URL = "https://claude.com/cai/oauth/authorize?code=true&state=abc"
SHORT = (
    "https://claude.ai/oauth/authorize?z-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcde"
)
LOGIN_SHORT = (
    "https://claude.ai/oauth/authorize?z--8jxG4IflCgeHra-yi9yKU0oMEtEtSK_0N6m4r0yy2Q"
)
LOGIN_EMAIL = (
    "https://claude.ai/oauth/authorize?"
    "z-KXFbi_xFEDDfp3EJGxX1z-wcc-pNVY7tjgLM9nADA_k&login_hint=test%40example.com"
)
CONSOLE_SHORT = (
    "https://platform.claude.com/oauth/authorize?"
    "T-fDQFFzyb6otXYgI0XTrd9UZX-1lyx2P2EATo9PBIGyI"
)
CALLBACK = "https://platform.claude.com/oauth/code/callback"
MAGIC_LINK = "https://claude.ai/magic-link#AbCdEfGhIjKlMnOpQrStUvWxYz012345"
PROXY = "socks5h://slot-user:slot-pass@127.0.0.1:1080"
EMAIL = "owner@example.test"
CREDENTIALS = {"claudeAiOauth": {"accessToken": "a", "refreshToken": "r"}}

CLI = """#!__PYTHON__
import json, os, pathlib, sys

home = pathlib.Path(os.environ["HOME"])
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]

if args[:2] == ["auth", "login"]:
    (here / "login-args.json").write_text(
        json.dumps({"args": args, "env": dict(os.environ)})
    )
    print("Opening browser to sign in", flush=True)
    print("If the browser didn't open, visit:", flush=True)
    print("__URL__", flush=True)
    print("Paste code here if prompted >", end=" ", flush=True)
    if sys.stdin.readline().strip() != "__CODE__":
        print("Couldn't log in", flush=True)
        sys.exit(1)
    config = home / ".claude"
    config.mkdir(mode=0o700, exist_ok=True)
    (config / ".credentials.json").write_text('''__CREDENTIALS__''')
    sys.exit(0)

if args[:3] == ["auth", "status", "--json"] and __STATUS__:
    logged = (home / ".claude" / ".credentials.json").exists()
    report = {"loggedIn": logged, "authMethod": "oauth"}
    if logged:
        report["email"] = "owner@example.test"
    print(json.dumps(report))
    sys.exit(0)

sys.exit(2)
"""


class AuthUrlTests(unittest.TestCase):
    def test_extracts_the_authorize_url_from_terminal_text(self):
        self.assertEqual(login_auth_url(f"Browser didn't open? {URL}\nPaste code"), URL)
        self.assertEqual(login_auth_url("https://example.com/nope"), "")
        # A chunk boundary is not a URL boundary.
        self.assertEqual(capture_login_auth_url("", URL)[0], "")

    def test_joins_an_authorize_url_split_across_terminal_frames(self):
        cut = URL.index("oauth")
        first = capture_login_auth_url(
            "", f"If the browser didn't open, visit: {URL[:cut]}"
        )
        self.assertEqual(first[0], "")
        second = capture_login_auth_url(first[1], URL[cut:-1])
        self.assertEqual(second[0], "")
        third = capture_login_auth_url(second[1], f"{URL[-1]}\r\nPaste code here >")
        self.assertEqual(third[0], URL)

    def test_handles_line_wrapping_and_terminal_control_sequences(self):
        wrapped = URL.replace("&state=", "&\r\nstate=")
        self.assertEqual(
            capture_login_auth_url("", f"\x1b]8;;{wrapped}\x07\x1b[0m")[0], URL
        )
        self.assertEqual(
            capture_login_auth_url(
                "", "https://claude.com/cai/oauth/authorize?code=true&\r\n"
            )[0],
            "",
        )

    def test_extracts_short_urls_without_state_including_osc8_wrapping(self):
        self.assertEqual(login_auth_url(f"If the browser didn't open:\n{SHORT}"), SHORT)
        self.assertEqual(
            capture_login_auth_url(
                "",
                f"\x1b]8;;{SHORT}\x07\x1b[94m{SHORT}\x1b[39m\x1b]8;;\x07"
                "\r\nPaste code here if prompted >",
            )[0],
            SHORT,
        )
        cut = SHORT.index("z-") + 10
        first = capture_login_auth_url("", f"\x1b]8;;{SHORT[:cut]}")
        self.assertEqual(first[0], "")
        self.assertEqual(
            capture_login_auth_url(first[1], f"{SHORT[cut:]}\x07")[0], SHORT
        )
        self.assertEqual(
            login_auth_url("https://claude.ai/oauth/authorize?z-short"), ""
        )
        self.assertEqual(
            login_auth_url("https://claude.ai/oauth/authorize?code=true"), ""
        )

    def test_extracts_official_short_and_full_urls_across_domains(self):
        for sample in (LOGIN_SHORT, LOGIN_EMAIL, CONSOLE_SHORT):
            with self.subTest(sample=sample):
                self.assertEqual(
                    login_auth_url(
                        "If the browser didn't open, visit:\r\n"
                        f"\x1b]8;;{sample}\x07\x1b[94m{sample[:40]}\x1b[39m"
                        "\x1b]8;;\x07\r\n"
                    ),
                    sample,
                )
                self.assertEqual(login_auth_url(f"Visit {sample}\n"), sample)
        st_terminated = (
            f"\x1b]8;id=st1;{LOGIN_EMAIL}\x1b\\\x1b[94m{LOGIN_EMAIL[:60]}"
            "\x1b[39m\x1b]8;;\x1b\\"
        )
        self.assertEqual(login_auth_url(st_terminated), LOGIN_EMAIL)
        self.assertEqual(capture_login_auth_url("", st_terminated)[0], LOGIN_EMAIL)

    def test_prefers_a_complete_osc8_link_over_wrapped_visible_text(self):
        narrow = (
            f"\x1b]8;id=fykjms;{LOGIN_EMAIL}\x07"
            f"\x1b[38;5;246m{LOGIN_EMAIL[:48]}\x1b[39m\x1b]8;;\x07\r\r\n"
            f"\x1b]8;id=fykjms;{LOGIN_EMAIL}\x07"
            f"\x1b[38;5;246m{LOGIN_EMAIL[48:]}\x1b[39m\x1b]8;;\x07\r\r\n"
        )
        self.assertEqual(login_auth_url(narrow), LOGIN_EMAIL)
        self.assertEqual(capture_login_auth_url("", narrow)[0], LOGIN_EMAIL)

    def test_non_auth_osc8_links_fall_back_to_the_stripped_text(self):
        fallback = (
            "\x1b]8;;https://docs.anthropic.com\x07docs\x1b]8;;\x07 "
            f"\x1b[94m{URL.replace('&state=', '&\x1b[39m\r\n\x1b[94mstate=')}"
            "\x1b[39m\r\n"
        )
        self.assertEqual(capture_login_auth_url("", fallback)[0], URL)

    def test_rejects_truncated_tokens_disallowed_origins_and_bad_urls(self):
        for rejected in (
            "https://claude.ai/oauth/authorize?I3LzGmeKD8DuhU5fq-rWsF04-s",
            "https://claude.ai/oauth/authorize?" + "a" * 43,
            "https://claude.ai/oauth/authorize?z-" + "a" * 42 + "~",
            "https://claude.ai/oauth/authorize?foo=bar&" + SHORT.split("?")[1],
            "https://evil.claude.ai/oauth/authorize?" + SHORT.split("?")[1],
            "https://claude.com/oauth/authorize?" + SHORT.split("?")[1],
            "https://claude.ai/cai/oauth/authorize?" + SHORT.split("?")[1],
            "\x1b]8;;https://claude.ai:8443/oauth/authorize?state=abc\x07click\x1b]8;;\x07",
            "\x1b]8;;https://user@claude.ai/oauth/authorize?state=abc\x07click\x1b]8;;\x07",
            "\x1b]8;;https://claude.ai:99999/oauth/authorize?state=abc\x07",
            "\x1b]8;;https://[::1/oauth/authorize?state=abc\x07",
        ):
            with self.subTest(rejected=rejected):
                self.assertEqual(login_auth_url(rejected), "")


class AuthCodeTests(unittest.TestCase):
    def test_accepts_only_a_code_and_its_state(self):
        self.assertEqual(login_auth_code(" code#state "), "code#state")
        self.assertEqual(login_auth_code("code only"), "")
        self.assertEqual(login_auth_code("code#state#extra"), "")
        self.assertEqual(login_auth_code("code#sta\x1bte"), "")
        self.assertEqual(login_auth_code(None), "")

    def test_normalizes_only_recognized_callback_links(self):
        self.assertEqual(
            login_auth_code(f"{CALLBACK}?state=abc&code=oauth%2Dcode"),
            "oauth-code#abc",
        )
        self.assertEqual(
            login_auth_code(
                "https://console.anthropic.com/oauth/code/callback?code=valid&state=abc"
            ),
            "valid#abc",
        )
        for rejected in (
            f"{CALLBACK}?code=abc%0Dexit&state=abc",
            f"{CALLBACK}?code=valid&state=abc&state=xyz",
            f"{CALLBACK}?error=access_denied&code=valid&state=abc",
            "https://platform.claude.com.example.test/oauth/code/callback?code=valid&state=abc",
            f"{CALLBACK}?code=valid",
        ):
            with self.subTest(rejected=rejected):
                self.assertEqual(login_auth_code(rejected), "")


class PasteTests(unittest.TestCase):
    def test_a_callback_link_is_the_cli_code_not_a_page_to_open(self):
        self.assertEqual(
            classify_paste(f"{CALLBACK}?code=oauth-code&state=state"),
            ("code", "oauth-code#state"),
        )
        self.assertEqual(
            classify_paste(" oauth-code#state "), ("code", "oauth-code#state")
        )

    def test_a_magic_link_is_something_the_guest_browser_must_open(self):
        self.assertEqual(classify_paste(MAGIC_LINK), ("link", MAGIC_LINK))
        self.assertEqual(classify_paste("https://claude.ai/login?code=abc"), ("", ""))
        real_shape = MAGIC_LINK + ":" + "b" * 28
        self.assertEqual(classify_paste(real_shape), ("link", real_shape))
        for suffix in ("?next=https://example.test", "#x", ":", ":one:two", "%0a"):
            self.assertFalse(valid_mail_link(MAGIC_LINK + suffix))

    def test_a_short_code_is_typed_into_the_login_page(self):
        self.assertEqual(classify_paste("123456"), ("page", "123456"))
        self.assertEqual(classify_paste("A1B2-C3"), ("", ""))
        self.assertEqual(classify_paste("abcdef"), ("", ""))

    def test_only_claude_hosts_are_opened_by_the_guest_browser(self):
        self.assertTrue(valid_mail_link(MAGIC_LINK))
        for rejected in (
            "http://claude.ai/login",
            "https://evil.example/login",
            "https://claude.ai.example.test/login",
            "https://user@claude.ai/login",
            "https://claude.ai/login\r\nX: y",
            "javascript:alert(1)",
            "",
        ):
            with self.subTest(rejected=rejected):
                self.assertFalse(valid_mail_link(rejected))

    def test_only_an_address_is_accepted_as_the_email(self):
        self.assertTrue(valid_email(EMAIL))
        for rejected in (
            "",
            "owner",
            "owner@example",
            "owner@example.test\r\nBcc: x",
            "owner name@example.test",
            "<owner@example.test>",
            "owner@example.test" + "x" * 320,
            None,
        ):
            with self.subTest(rejected=rejected):
                self.assertFalse(valid_email(rejected))

    def test_reads_the_code_a_consent_page_displays(self):
        shown = "AbCdEfGhIjKlMnOpQrStUvWxYz012345#ZyXwVuTsRqPoNmLkJiHgFeDcBa987654"
        page = f"Copy this code\n{shown}\nand paste it into the terminal"
        self.assertEqual(page_reference(page), shown)
        self.assertEqual(page_reference("Authorize Claude Code"), "")
        self.assertEqual(page_reference(None), "")

    def test_the_browser_language_and_timezone_come_from_the_guest(self):
        self.assertEqual(guest_lang({"LANG": "C.UTF-8"}), "en-US")
        self.assertEqual(guest_lang({"LANG": "zh_CN.UTF-8"}), "zh-CN")
        self.assertEqual(guest_lang({"LC_ALL": "de_DE.UTF-8", "LANG": "C"}), "de-DE")
        self.assertEqual(guest_timezone({"TZ": "Asia/Shanghai"}), "Asia/Shanghai")
        self.assertEqual(guest_timezone({"TZ": "../../etc/passwd"}), "UTC")


# -- the loopback bridge over the slot's exit -------------------------------


def _exact(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise OSError("closed")
        data += chunk
    return data


class FakeExit:
    """A SOCKS5 or HTTP upstream that records what the bridge asked for."""

    def __init__(self, kind, user="slot-user", password="slot-pass"):
        self.kind = kind
        self.user = user
        self.password = password
        self.targets = []
        self.auths = []
        self.requests = []
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.listener.settimeout(0.5)
        self.port = self.listener.getsockname()[1]
        self.stopping = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        self.stopping.set()
        self.listener.close()

    def url(self, scheme):
        return f"{scheme}://{self.user}:{self.password}@127.0.0.1:{self.port}"

    def _serve(self):
        while not self.stopping.is_set():
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        try:
            if self.kind == "socks":
                self._socks(conn)
            else:
                self._http(conn)
        except OSError:
            pass
        finally:
            conn.close()

    def _socks(self, conn):
        head = _exact(conn, 2)
        methods = _exact(conn, head[1])
        if 2 not in methods:
            conn.sendall(b"\x05\x00")
        else:
            conn.sendall(b"\x05\x02")
            version = _exact(conn, 2)
            user = _exact(conn, version[1]).decode()
            secret = _exact(conn, _exact(conn, 1)[0]).decode()
            self.auths.append((user, secret))
            ok = (user, secret) == (self.user, self.password)
            conn.sendall(b"\x01\x00" if ok else b"\x01\x01")
            if not ok:
                return
        request = _exact(conn, 4)
        if request[3] == 3:
            host = _exact(conn, _exact(conn, 1)[0]).decode()
        elif request[3] == 1:
            host = socket.inet_ntoa(_exact(conn, 4))
        else:
            host = socket.inet_ntop(socket.AF_INET6, _exact(conn, 16))
        port = struct.unpack(">H", _exact(conn, 2))[0]
        self.targets.append((host, port, request[3]))
        conn.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("127.0.0.1") + b"\x00\x00")
        self._echo(conn)

    def _http(self, conn):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
        head = data.split(b"\r\n\r\n", 1)[0]
        self.requests.append(head.decode("latin1"))
        first = head.split(b"\r\n", 1)[0].decode("latin1")
        if first.startswith("CONNECT"):
            self.targets.append(first.split(" ")[1])
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self._echo(conn)
            return
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

    @staticmethod
    def _echo(conn):
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                return
            conn.sendall(chunk)


class SandboxTests(unittest.TestCase):
    def test_debian_sandbox_reports(self):
        report = (
            "Layer 1 Sandbox\tNamespace\nPID namespaces\tYes\nNetwork namespaces\tYes"
            "\nSeccomp-BPF sandbox\tYes\nSeccomp-BPF sandbox supports TSYNC\tYes"
        )
        self.assertTrue(sandbox_status_ok(report))
        self.assertTrue(
            sandbox_status_ok("Namespace Sandbox Yes Seccomp-BPF sandbox Yes")
        )
        for unsafe in (
            None,
            "",
            "Seccomp-BPF sandbox Yes",
            "Namespace Sandbox Yes",
            report.replace("Layer 1 Sandbox\tNamespace", "Layer 1 Sandbox\tNone"),
            report.replace("Network namespaces\tYes", "Network namespaces\tNo"),
            report.replace("Seccomp-BPF sandbox\tYes", "Seccomp-BPF sandbox\tNo"),
        ):
            self.assertFalse(sandbox_status_ok(unsafe))


class BridgeTests(unittest.TestCase):
    def connect(self, bridge):
        client = socket.create_connection(bridge.address, timeout=10)
        self.addCleanup(client.close)
        client.sendall(b"CONNECT claude.ai:443 HTTP/1.1\r\nHost: claude.ai:443\r\n\r\n")
        assert _exact(client, len(b"HTTP/1.1 200 Connection Established\r\n\r\n")) == (
            b"HTTP/1.1 200 Connection Established\r\n\r\n"
        ), "no tunnel"
        return client

    def test_a_socks5_exit_resolves_the_name_and_authenticates_for_the_browser(self):
        upstream = FakeExit("socks")
        self.addCleanup(upstream.close)
        bridge = ProxyBridge(upstream.url("socks5h")).start()
        self.addCleanup(bridge.close)
        self.assertEqual(bridge.url, f"http://127.0.0.1:{bridge.address[1]}")
        client = self.connect(bridge)
        client.sendall(b"hello")
        self.assertEqual(client.recv(5), b"hello")
        # Address type 3: the exit resolves claude.ai, as socks5h promises.
        self.assertEqual(upstream.targets, [("claude.ai", 443, 3)])
        self.assertEqual(upstream.auths, [("slot-user", "slot-pass")])

    def test_native_login_and_terminal_use_only_the_local_http_endpoint(self):
        for scheme in ("socks5h", "socks5"):
            with closing(FakeExit("socks")) as upstream, tempfile.TemporaryDirectory() as root:
                with cli_proxy(upstream.url(scheme)) as endpoint:
                    self.assertRegex(endpoint, r"^http://127\.0\.0\.1:[0-9]+$")
                    write_proxy(endpoint, Path(root))
                    env = apply_proxy({"https_proxy": "wrong"}, root)
                    self.assertEqual(env["https_proxy"], endpoint)
                    self.assertEqual(env["HTTPS_PROXY"], endpoint)
                    self.assertEqual(env["no_proxy"], "127.0.0.1,localhost,::1")
                    self.assertNotIn("slot-pass", str(env))
                    # Independent terminal and authorization clients share one exit.
                    for host in ("api.anthropic.com", "platform.claude.com"):
                        with socket.create_connection(
                            ("127.0.0.1", int(endpoint.rsplit(":", 1)[1])), timeout=4
                        ) as client:
                            client.sendall(
                                f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode()
                            )
                            self.assertIn(b" 200 ", client.recv(1024))
                            client.sendall(b"tls-data")
                            self.assertEqual(_exact(client, 8), b"tls-data")
                    with closing(ProxyBridge(endpoint).start()) as browser:
                        client = self.connect(browser)
                        client.sendall(b"login")
                        self.assertEqual(_exact(client, 5), b"login")
                self.assertEqual(upstream.targets, [
                    ("api.anthropic.com", 443, 3),
                    ("platform.claude.com", 443, 3),
                    ("claude.ai", 443, 3),
                ])
                self.assertEqual(upstream.auths, [("slot-user", "slot-pass")] * 3)

    def test_native_proxy_does_not_expand_browser_access_or_allow_direct_fallback(self):
        with closing(FakeExit("socks")) as upstream, cli_proxy(upstream.url("socks5h")) as endpoint:
            with closing(ProxyBridge(endpoint).start()) as browser:
                with socket.create_connection(browser.address, timeout=3) as client:
                    client.sendall(b"CONNECT mcp-proxy.anthropic.com:443 HTTP/1.1\r\n\r\n")
                    self.assertIn(b" 502 ", client.recv(1024))
            with mock.patch.object(ProxyBridge, "_socks", side_effect=ConnectionRefusedError):
                address = ("127.0.0.1", int(endpoint.rsplit(":", 1)[1]))
                with socket.create_connection(address, timeout=4) as client:
                    client.sendall(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n\r\n")
                    self.assertIn(b" 502 ", client.recv(1024))
            self.assertEqual(upstream.targets, [])

    def test_an_http_exit_tunnels_the_browser_with_its_credential(self):
        upstream = FakeExit("http")
        self.addCleanup(upstream.close)
        bridge = ProxyBridge(upstream.url("http")).start()
        self.addCleanup(bridge.close)
        client = self.connect(bridge)
        client.sendall(b"hello")
        self.assertEqual(client.recv(5), b"hello")
        self.assertEqual(upstream.targets, ["claude.ai:443"])
        self.assertIn("Proxy-Authorization: Basic ", upstream.requests[0])
        self.assertNotIn("slot-pass", bridge.url)

    def test_rejects_plain_http_and_offsite_tunnels_before_dial(self):
        bridge = ProxyBridge(None).start()
        self.addCleanup(bridge.close)
        for line in (
            "GET http://example.test/x",
            "CONNECT localhost:443",
            "CONNECT claude.ai:80",
            "CONNECT [claude.ai]:443",
            "CONNECT claude.ai.example.test:443",
            "CONNECT 169.254.169.254:443",
        ):
            with closing(socket.create_connection(bridge.address, timeout=5)) as client:
                client.sendall((line + " HTTP/1.1\r\n\r\n").encode())
                self.assertTrue(client.recv(128).startswith(b"HTTP/1.1 502"))

    def test_a_refused_tunnel_is_reported_and_never_leaks_the_exit(self):
        upstream = FakeExit("socks", password="exit-secret")
        self.addCleanup(upstream.close)
        # The bridge authenticates with its own credential, which this exit
        # refuses: nothing is tunnelled and nothing is echoed back.
        bridge = ProxyBridge(
            f"socks5h://slot-user:slot-pass@127.0.0.1:{upstream.port}"
        ).start()
        self.addCleanup(bridge.close)
        client = socket.create_connection(bridge.address, timeout=10)
        self.addCleanup(client.close)
        client.sendall(b"CONNECT claude.ai:443 HTTP/1.1\r\n\r\n")
        self.assertTrue(client.recv(64).startswith(b"HTTP/1.1 502"))
        self.assertEqual(upstream.targets, [])
        self.assertNotIn("slot-pass", bridge.url)
        self.assertNotIn("exit-secret", bridge.url)


class FakeBrowser:
    """The guest's Chromium, as the flow sees it. Records everything asked."""

    def __init__(self, code="oauth-code#state", error=None):
        self.code = code
        self.error = error
        self.opened = None
        self.email = None
        self.applied = []
        self.closed = False
        self.started = threading.Event()

    def start(self, url, email):
        self.opened = url
        self.email = email
        self.started.set()
        if self.error is not None:
            raise self.error

    def apply(self, kind, value):
        self.applied.append((kind, value))

    def wait_for_code(self, deadline):
        return self.code

    def describe(self):
        return "Claude · https://claude.ai/login"

    def diagnose(self):
        return {
            "title": "Claude",
            "url": "https://claude.ai/login",
            "fields": [],
            "buttons": [],
            "text": "",
        }

    def screenshot(self):
        return b"\x89PNG\r\n\x1a\n"

    def close(self):
        self.closed = True


class LoginFlowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "home"
        self.home.mkdir()
        self.cli = self.stub("claude", status="True")
        self.browser = FakeBrowser()
        self.login = self.make(self.browser)
        self.addCleanup(self.login.close)

    def make(self, browser, name="claude", status="True", sessions=None):
        login = Login(
            home=self.home,
            command=[str(self.stub(name, status=status))],
            sessions=sessions or (lambda: browser),
        )
        self.addCleanup(login.close)
        return login

    def stub(self, name, *, status):
        """A stub official CLI: `auth login` and optionally `auth status`."""
        file = self.root / name
        file.write_text(
            CLI.replace("__PYTHON__", sys.executable)
            .replace("__URL__", SHORT)
            .replace("__CODE__", "oauth-code#state")
            .replace("__CREDENTIALS__", json.dumps(CREDENTIALS))
            .replace("__STATUS__", status)
        )
        file.chmod(0o755)
        return file

    def spawn_args(self):
        return json.loads((self.root / "login-args.json").read_text())

    def await_state(self, phase, login=None, timeout=10):
        login = login or self.login
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = login.state()
            if state["state"] == phase:
                return state
            time.sleep(0.05)
        self.fail(f"login never reached {phase}: {login.state()}")

    def assert_verified(self, login, raw):
        # submit waits at most RESPONSE_WAIT for the background CLI verification.
        reply = login.submit(raw, login.state().get("attempt"))
        if reply["state"] == "verifying":
            self.assertFalse(reply["loggedIn"])
            reply = self.await_state("done", login)
        self.assertEqual(reply["state"], "done")
        self.assertTrue(reply["loggedIn"])

    def test_start_returns_the_authorize_url_without_a_browser(self):
        state = self.login.start(EMAIL)
        self.assertTrue(state["active"])
        self.assertEqual(state["url"], SHORT)
        self.assertFalse(state["loggedIn"])
        # The authorize URL never carries the email, a key or a credential.
        self.assertLessEqual(
            set(state),
            {
                "state",
                "active",
                "url",
                "hint",
                "loggedIn",
                "attempt",
                "browser",
                "browserAvailable",
            },
        )
        self.assertNotIn(EMAIL, json.dumps(state))
        waiting = self.await_state("awaiting_code")
        self.assertIn("code#state", waiting["hint"])
        # No browser is started at all: the owner opens the link themselves.
        self.assertFalse(self.browser.started.is_set())
        self.assertIsNone(self.browser.opened)
        self.assertEqual(self.browser.applied, [])
        # The legacy native_login_launch environment: real sign-in link, no
        # provider key, no base URL and the guest HOME.
        args = self.spawn_args()
        self.assertEqual(args["args"], ["auth", "login", "--email", EMAIL])
        env = args["env"]
        self.assertEqual(env["KIN_AUTH_LOGIN"], "1")
        self.assertEqual(env["BROWSER"], "true")
        self.assertEqual(env["CLAUDE_CODE_FULL_SIGN_IN_LINK"], "1")
        self.assertEqual(env["CLAUDE_CODE_USE_VERTEX"], "0")
        self.assertEqual(env["ANTHROPIC_API_KEY"], "")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "")
        self.assertEqual(env["HOME"], str(self.home))

    def test_a_mail_link_is_refused_because_no_browser_handles_it(self):
        self.login.start(EMAIL)
        self.await_state("awaiting_code")
        with self.assertRaises(Failure) as caught:
            self.login.submit(MAGIC_LINK, self.login.state().get("attempt"))
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("code#state", str(caught.exception))
        self.assertEqual(self.browser.applied, [])

    def test_a_code_is_only_the_cli_code_not_a_page_code(self):
        self.login.start(EMAIL)
        self.await_state("awaiting_code")
        with self.assertRaises(Failure) as caught:
            self.login.submit("123456", self.login.state().get("attempt"))
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(self.browser.applied, [])

    def test_a_bare_code_cannot_supply_its_own_state(self):
        started = self.login.start(EMAIL)
        self.login.current.url = SHORT + "&state=state"
        with self.assertRaises(Failure) as caught:
            self.login.submit("oauth-code", started["attempt"])
        self.assertEqual(caught.exception.code, 400)

    def test_a_callback_link_from_another_login_is_refused(self):
        self.login.start(EMAIL)
        self.await_state("awaiting_code")
        self.login.current.url = SHORT + "&state=state"
        with self.assertRaises(Failure) as caught:
            self.login.submit(
                "oauth-code#other-state", self.login.state().get("attempt")
            )
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("state", str(caught.exception))
        # The login is still waiting: the right callback now completes it.
        self.assert_verified(self.login, "oauth-code#state")

    def test_a_pasted_code_or_callback_link_goes_straight_to_the_cli(self):
        for raw in ("oauth-code#state", f"{CALLBACK}?code=oauth-code&state=state"):
            with self.subTest(raw=raw[:40]):
                browser = FakeBrowser()
                self.home = self.root / f"fresh-{len(raw)}"
                self.home.mkdir()
                login = self.make(browser, name=f"claude-{len(raw)}")
                login.start(EMAIL)
                self.await_state("awaiting_code", login)
                self.assert_verified(login, raw)
                self.assertEqual(browser.applied, [])

    def test_a_bound_exit_reaches_the_login_only_through_its_environment(self):
        write_proxy(PROXY, self.home)
        self.login.start(EMAIL)
        self.assertEqual(self.spawn_args()["env"]["HTTPS_PROXY"], PROXY)
        self.assertEqual(self.login.current.proxy, PROXY)
        # The credential is never handed back through the state reply.
        self.assertNotIn("slot-pass", json.dumps(self.login.state()))

    def test_without_an_email_the_cli_runs_plain_auth_login(self):
        state = self.login.start("")
        self.assertTrue(state["active"])
        self.assertEqual(state["url"], SHORT)
        self.await_state("awaiting_code")
        args = self.spawn_args()
        self.assertEqual(args["args"], ["auth", "login"])
        self.assert_verified(self.login, "oauth-code#state")

    def test_a_malformed_email_starts_nothing(self):
        for raw in ("owner", "owner@example", "a@b.test\r\nX: y", "x" * 400):
            with self.subTest(raw=raw[:20]):
                with self.assertRaises(Failure) as caught:
                    self.login.start(raw)
                self.assertEqual(caught.exception.code, 400)
        self.assertEqual(self.login.state()["state"], "idle")

    def test_a_malformed_paste_is_refused_without_touching_the_login(self):
        self.login.start(EMAIL)
        self.await_state("awaiting_code")
        for raw in ("", "nonsense", "https://evil.example/x", "x" * 5000):
            with self.subTest(raw=raw[:20]):
                with self.assertRaises(Failure) as caught:
                    self.login.submit(raw, self.login.state().get("attempt"))
                self.assertEqual(caught.exception.code, 400)
        self.assertTrue(self.login.state()["active"])

    def test_a_login_that_was_never_started_cannot_be_completed(self):
        with self.assertRaises(Failure) as caught:
            self.login.submit("oauth-code#state", self.login.state().get("attempt"))
        self.assertEqual(caught.exception.code, 409)

    def test_a_bad_code_ends_the_attempt_with_an_error(self):
        login = self.make(FakeBrowser(), name="claude-refused")
        login.start(EMAIL)
        self.await_state("awaiting_code", login)
        login.submit("other-code#state", login.state().get("attempt"))
        state = self.await_state("error", login)
        self.assertFalse(state["loggedIn"])
        self.assertFalse(state["active"])
        self.assertIsNone(state["url"])

    def test_an_expired_login_releases_the_browser_and_the_cli(self):
        self.login.start(EMAIL)
        self.await_state("awaiting_code")
        self.login.current.expires = time.monotonic() - 1
        state = self.login.state()
        self.assertEqual(state["state"], "error")
        self.assertIn("超时", state["message"])
        self.assertFalse(state["active"])
        with self.assertRaises(Failure) as caught:
            self.login.submit("oauth-code#state", self.login.state().get("attempt"))
        self.assertEqual(caught.exception.code, 409)

    def test_a_new_login_needs_cancellation_of_the_previous_attempt(self):
        first = self.login.start(EMAIL)
        with self.assertRaises(Failure):
            self.login.start(EMAIL)
        self.login.cancel(first["attempt"])
        second = self.login.start(EMAIL)
        self.assertEqual(second["url"], SHORT)
        self.assertNotEqual(first["attempt"], second["attempt"])
        for attempt in (first["attempt"], None):
            with self.assertRaises(Failure):
                self.login.submit("oauth-code#state", attempt)
        self.await_state("awaiting_code")

    def test_a_guest_without_a_browser_still_accepts_a_code(self):
        login = Login(home=self.home, command=[str(self.cli)])
        self.addCleanup(login.close)
        with mock.patch("browserlogin.browser_capability", return_value=(False, False)):
            started = login.start(EMAIL)
        self.assertTrue(started["active"])
        self.assertEqual(started["url"], SHORT)
        self.await_state("awaiting_code", login)
        self.assertEqual(
            login.submit("oauth-code#state", login.state().get("attempt"))["state"],
            "done",
        )

    def test_a_cli_without_a_status_command_does_not_read_credential_files(self):
        login = self.make(FakeBrowser(), name="claude-min", status="False")
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / ".credentials.json").write_text(
            json.dumps(CREDENTIALS)
        )
        login.start(EMAIL)
        state = self.await_state("error", login)
        self.assertFalse(state["loggedIn"])
        self.assertTrue(state["statusUnknown"])
        self.assertFalse((self.root / "login-args.json").exists())

    def test_an_unreadable_proxy_binding_is_refused(self):
        file = self.home / ".config" / "orbit" / "proxy"
        file.parent.mkdir(parents=True, mode=0o700)
        file.write_text("not a proxy\n")
        file.chmod(0o600)
        with self.assertRaises(Failure) as caught:
            self.login.start(EMAIL)
        self.assertEqual(caught.exception.code, 503)

    def test_login_is_bound_to_this_slot_and_attempt(self):
        started = self.login.start(EMAIL, browser=True)
        waiting = self.await_state("awaiting_mail")
        self.assertEqual(waiting["attempt"], started["attempt"])
        self.assertTrue(waiting["browser"])
        self.assertNotIn(EMAIL, json.dumps(waiting))
        self.assertNotIn(SHORT, json.dumps(waiting))
        self.assertEqual(self.browser.email, EMAIL)
        self.assertEqual(self.spawn_args()["args"], ["auth", "login"])
        for bad in (None, [], "0" * 32, "x", waiting["attempt"].upper()):
            with self.assertRaises(Failure):
                self.login.submit(MAGIC_LINK, bad)
        for bad in (
            SHORT,
            "https://user@claude.ai/magic-link#abc",
            "oauth-code#state",
            "present\n123456",
            "https://claude.ai/login?code=abc",
            "A1B2C3",
        ):
            with self.assertRaises(Failure):
                self.login.submit(bad, started["attempt"])
        self.assertFalse(self.browser.applied)
        self.login.submit(MAGIC_LINK, started["attempt"])
        done = self.await_state("done")
        self.assertEqual(self.browser.applied, [("link", MAGIC_LINK)])
        self.assertTrue(self.browser.closed)
        self.assertNotIn(MAGIC_LINK, json.dumps(done))
        self.assertFalse((self.home / ".orbit-signin-pending").exists())
        with self.assertRaises(Failure):
            self.login.submit(MAGIC_LINK, started["attempt"])

    def test_old_login_is_never_replaced_or_called_new_success(self):
        (self.home / ".claude").mkdir()
        old = self.home / ".claude" / ".credentials.json"
        old.write_text("test-old")
        self.login.start(EMAIL, browser=True)
        verdict = self.await_state("error")
        self.assertTrue(verdict["loggedIn"])
        self.assertFalse((self.root / "login-args.json").exists())
        self.assertFalse(self.browser.started.is_set())
        self.assertEqual(old.read_text(), "test-old")

    def test_wrong_account_requires_review_even_after_restart(self):
        self.login.start("another@example.test", browser=True)
        current = self.await_state("awaiting_mail")
        self.login.submit("123456", current["attempt"])
        result = self.await_state("error")
        self.assertTrue(result["needsReview"])
        with self.assertRaises(Failure):
            self.login.check_ready()
        fresh = self.make(FakeBrowser(), name="other-cli")
        with self.assertRaises(Failure):
            fresh.check_ready()
        self.assertTrue(fresh.state()["needsReview"])
        with (
            mock.patch.object(fresh, "_cli_status", return_value={"loggedIn": False}),
            mock.patch("browserlogin.STATUS_TTL", 0),
        ):
            self.assertNotIn("needsReview", fresh.state())
        fresh.check_ready()

    def test_nonzero_exit_cannot_be_rescued_by_a_stale_positive_status(self):
        started = self.login.start(EMAIL)
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / ".credentials.json").write_text("old")
        self.login.submit("bad-code#state", started["attempt"])
        state = self.await_state("error")
        self.assertTrue(state["needsReview"])
        self.assertFalse(state["active"])

    def test_region_redirect_ends_instead_of_showing_mail_sent(self):
        self.browser.error = RegionUnavailable()
        self.login.start(EMAIL, browser=True)
        state = self.await_state("error")
        self.assertIn("地区", state["message"])
        self.assertFalse(state["active"])
        self.assertIsNone(state["url"])
        self.assertTrue(self.browser.closed)

    def test_no_sensitive_browser_diagnostics_on_fallback(self):
        secret = secrets.token_urlsafe(18)
        self.browser.error = RuntimeError(secret)
        started = self.login.start(EMAIL, browser=True)
        state = self.await_state("needs_user")
        self.assertEqual(state["url"], SHORT)
        self.assertNotIn(secret, json.dumps(state))
        self.assertNotIn("page", state)
        self.assertTrue(self.browser.closed)
        self.login.submit("oauth-code#state", started["attempt"])
        self.assertTrue(self.await_state("done")["loggedIn"])

    def test_missing_managed_proxy_never_becomes_direct(self):
        login = Login(home=self.home, command=[str(self.cli)], expected_proxy=PROXY)
        self.addCleanup(login.close)
        with mock.patch.object(login, "_cli_status") as status:
            with self.assertRaises(Failure):
                login.start("")
            self.assertTrue(login.state()["statusUnknown"])
            status.assert_not_called()
            write_proxy("http://127.0.0.1:3128", self.home)
            with self.assertRaises(Failure):
                login.start("")
            status.assert_not_called()

    def test_cancel_in_flight_mail_prevents_a_delayed_callback_from_affecting_next_login(
        self,
    ):
        first = self.login.start(EMAIL, browser=True)
        self.await_state("awaiting_mail")
        entered, release, completed = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        original = self.login._complete

        def slow_callback(deadline):
            entered.set()
            release.wait(5)
            return "oauth-code#state"

        def observed(*args):
            try:
                return original(*args)
            finally:
                completed.set()

        self.browser.wait_for_code = slow_callback
        with mock.patch.object(self.login, "_complete", observed):
            self.login.submit(MAGIC_LINK, first["attempt"])
            self.assertTrue(entered.wait(4))
            self.assertTrue(self.login.state()["canCancel"])
            with self.assertRaises(Failure):
                self.login.submit(MAGIC_LINK, first["attempt"])
            self.login.cancel(first["attempt"])
            second = self.login.start("")
            release.set()
            self.assertTrue(completed.wait(4))
            self.assertEqual(self.login.state()["attempt"], second["attempt"])
            self.assertFalse((self.home / ".claude").exists())
            self.login.submit("oauth-code#state", second["attempt"])
            self.assertTrue(self.await_state("done")["loggedIn"])

    def test_timeout_does_not_require_panel_polling(self):
        with mock.patch("browserlogin.LOGIN_TTL", 1.5):
            self.login.start(EMAIL)
            item = self.login.current
            self.assertIsNotNone(item)
            item.timer.join(4)
            self.assertIsNone(self.login.current)
            self.assertIsNotNone(item.process.poll())

    def test_early_exit_expires_immediately(self):
        self.login.start(EMAIL)
        process = self.login.current.process
        process.stdin.close()
        process.wait(timeout=3)
        self.assertEqual(self.login.state()["state"], "error")

    def test_late_reply_never_observes_another_attempt(self):
        first = self.login.start(EMAIL)
        item = self.login.current
        self.login.cancel(first["attempt"])
        second = self.login.start(EMAIL)
        self.login.cancel(second["attempt"])
        with self.assertRaises(Failure):
            self.login._reply(item)


@contextmanager
def gateway(home, cli, browser):
    server = start_gateway(["fixture-key"], port=0)
    try:
        server.login = Login(home=home, command=[str(cli)], sessions=lambda: browser)
        yield server
    finally:
        server.login.close()
        server.server_close()
        server.shutdown()


class GatewayLoginTests(unittest.TestCase):
    """The guest HTTP surface: one slot key, one login, never an inference turn."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "home"
        self.home.mkdir()
        self.cli = self.root / "claude"
        self.cli.write_text(
            CLI.replace("__PYTHON__", sys.executable)
            .replace("__URL__", SHORT)
            .replace("__CODE__", "oauth-code#state")
            .replace("__CREDENTIALS__", json.dumps(CREDENTIALS))
            .replace("__STATUS__", "True")
        )
        self.cli.chmod(0o755)
        self.browser = FakeBrowser()
        self.server = self.enterContext(gateway(self.home, self.cli, self.browser))

    def request(self, method, path, body=None, key="fixture-key"):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        if key:
            headers["x-api-key"] = key
        with closing(
            http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=30)
        ) as conn:
            conn.request(method, path, data, headers)
            with conn.getresponse() as res:
                return res.status, json.loads(res.read())

    def expect_error(self, status, payload):
        self.assertEqual(payload["type"], "error")
        self.assertEqual(payload["error"]["code"], str(status))

    def await_state(self, phase, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status, state = self.request("GET", "/v1/login")
            self.assertEqual(status, 200)
            if state["state"] == phase:
                return state
            time.sleep(0.05)
        self.fail(f"login never reached {phase}")

    def test_login_state_and_actions_are_slot_key_only(self):
        self.expect_error(401, self.request("GET", "/v1/login", key=None)[1])
        self.expect_error(
            401, self.request("POST", "/v1/login", {"email": EMAIL}, key="")[1]
        )
        status, state = self.request("GET", "/v1/login")
        self.assertEqual(status, 200)
        self.assertEqual(
            state,
            {
                "state": "idle",
                "active": False,
                "browserAvailable": True,
                "url": None,
                "loggedIn": False,
            },
        )

        status, started = self.request("POST", "/v1/login", {"email": EMAIL})
        self.assertEqual(status, 200)
        self.assertTrue(started["active"])
        self.assertEqual(started["url"], SHORT)
        self.assertIn(started["state"], ("starting", "awaiting_code"))
        self.await_state("awaiting_code")
        # No browser is opened: the owner pastes the code#state themselves.
        self.assertIsNone(self.browser.email)

        status, done = self.request(
            "POST",
            "/v1/login/code",
            {
                "code": f"{CALLBACK}?code=oauth-code&state=state",
                "attempt": started["attempt"],
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(done["state"], "done")
        self.assertTrue(done["loggedIn"])
        self.assertFalse(done["active"])
        self.assertEqual(self.request("GET", "/v1/login")[1], done)
        # The address the owner typed never comes back, and neither does the
        # grant. Only the CLI's own verdict names the signed-in account.
        self.assertNotIn(EMAIL, json.dumps(started))
        self.assertNotIn("oauth-code", json.dumps(done))
        self.assertNotIn("accessToken", json.dumps(done))
        self.assertEqual(done["email"], EMAIL)

    def test_malformed_login_bodies_are_rejected(self):
        for path, body in (
            ("/v1/login", {}),
            ("/v1/login", {"email": "owner"}),
            ("/v1/login", {"email": EMAIL, "extra": True}),
            ("/v1/login", {"code": "code#state"}),
            ("/v1/login/code", {}),
            ("/v1/login/code", {"code": 7}),
            ("/v1/login/code", {"code": "code#state", "extra": True}),
            ("/v1/login/code", {"code": "nonsense"}),
        ):
            with self.subTest(path=path, body=body):
                status, payload = self.request("POST", path, body)
                self.assertEqual(status, 400)
                self.expect_error(400, payload)
        # A login that was never started cannot be completed by a code.
        status, payload = self.request(
            "POST", "/v1/login/code", {"code": "code#state", "attempt": "a" * 32}
        )
        self.assertEqual(status, 409)
        self.expect_error(409, payload)

    def test_only_native_slots_allow_login(self):
        for mode in ("demo", "deepseek"):
            self.server.mode = mode
            for method, path, data in (
                ("GET", "/v1/login", None),
                ("POST", "/v1/login", {"email": EMAIL, "browser": True}),
                ("POST", "/v1/login/code", {"code": "123456", "attempt": "a" * 32}),
                ("POST", "/v1/login/cancel", {"attempt": "a" * 32}),
            ):
                self.assertEqual(self.request(method, path, data)[0], 404)
        self.assertFalse(self.browser.started.is_set())

    def test_browser_post_is_explicit_and_cancel_removes_the_cli(self):
        for args in (
            {"browser": True, "email": ""},
            {"browser": 1, "email": EMAIL},
            {"email": None},
            {"email": EMAIL, "browser": False},
        ):
            self.assertEqual(self.request("POST", "/v1/login", args)[0], 400)
        status, started = self.request(
            "POST", "/v1/login", {"email": EMAIL, "browser": True}
        )
        self.assertEqual(status, 200)
        self.await_state("awaiting_mail")
        self.assertEqual(
            self.request("POST", "/v1/login/code", {"code": MAGIC_LINK})[0], 400
        )
        self.assertEqual(
            self.request("POST", "/v1/login/cancel", {"attempt": "1" * 32})[0], 409
        )
        status, stopped = self.request(
            "POST", "/v1/login/cancel", {"attempt": started["attempt"]}
        )
        self.assertEqual(status, 200)
        self.assertFalse(stopped["active"])
        self.assertTrue(self.browser.closed)

    def test_success_rotates_only_unclaimed_prewarmed_terminals(self):
        normal, pending, blank, starting = [mock.Mock() for _ in range(4)]
        for index, slot in enumerate((normal, pending, blank, starting)):
            slot.id, slot.turns, slot.pending = str(index), 0, {}
            slot.standby, slot.login_epoch = True, 0
            slot.deadline = time.monotonic() + 300
            slot.terminal = None
            slot.retired = threading.Event()
            slot.close.side_effect = slot.retired.set
        normal.standby, normal.turns = False, 2
        pending.standby, pending.pending = False, {"tool": {}}
        self.server.saved = {s.id: s for s in (normal, pending, blank)}
        self.server.running.add(starting)
        self.server.login.on_confirmed = self.server._refresh_signed_in_standby
        self.request("POST", "/v1/login", {"email": EMAIL, "browser": True})
        attempt = self.await_state("awaiting_mail")["attempt"]
        self.request("POST", "/v1/login/code", {"attempt": attempt, "code": MAGIC_LINK})
        self.await_state("done")
        self.assertEqual(set(self.server.saved.values()), {normal, pending})
        self.assertIn(starting, self.server.running)
        self.server.keep(starting, None)
        self.assertFalse(self.server.running)
        self.assertEqual(set(self.server.saved.values()), {normal, pending})
        self.assertTrue(blank.retired.wait(3))
        self.assertTrue(starting.retired.wait(3))
        normal.close.assert_not_called()
        pending.close.assert_not_called()
        blank.close.assert_called_once()
        starting.close.assert_called_once()

    def test_pending_review_stops_inference_without_starting_a_session(self):
        self.server.login._mark_pending()
        for route in ("messages", "chat/completions", "responses", "sessions"):
            self.assertEqual(self.request("POST", "/v1/" + route, {})[0], 409)
        self.assertFalse(self.server.running)

    def test_the_login_is_never_an_inference_request(self):
        for path in ("/v1/login", "/v1/login/code"):
            status, payload = self.request(
                "GET" if path == "/v1/login" else "POST",
                path,
                None if path == "/v1/login" else {"code": "code#state"},
            )
            if path == "/v1/login":
                self.assertEqual(status, 200)
                self.assertNotIn("queue", payload)


class VerificationCodePageTest(unittest.TestCase):
    """The magic-link page that shows a one-time code instead of signing in."""

    PAGE = """Cookie settings

Use verification code to continue
Enter this verification code where you first tried to sign in
947565
Copy code
Sign in here instead
"""

    def test_reads_the_code_off_the_page(self):
        self.assertEqual(verification_code(self.PAGE), "947565")

    def test_ignores_pages_without_the_verification_wording(self):
        self.assertEqual(verification_code("Check your email 123456"), "")
        self.assertEqual(verification_code(None), "")
        self.assertEqual(verification_code(""), "")

    def test_code_survives_a_reordered_page(self):
        text = (
            "Enter this verification code where you first tried to sign in\n\n 004242\n"
        )
        self.assertEqual(verification_code(text), "004242")


class AuthStateTests(unittest.TestCase):
    """`state` is read from the authorize URL to match a pasted callback link."""

    def test_state_is_read_from_the_authorize_url(self):
        url = "https://claude.com/cai/oauth/authorize?client_id=x&state=abc123&login_hint=a%40b.cv"
        self.assertEqual(auth_state(url), "abc123")

    def test_no_state_is_empty(self):
        self.assertEqual(auth_state("https://claude.ai/oauth/authorize?z-abc"), "")
        self.assertEqual(auth_state(""), "")
        self.assertEqual(auth_state(None), "")


if __name__ == "__main__":
    unittest.main()
