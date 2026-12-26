"""In-guest browser login: URL reading, paste classification, the exit bridge.

The CLI is a stub and the browser is fake, so the whole flow is exercised
without a Chromium, an X server or a network. The samples mirror
web/src/lib/login-terminal.test.ts so the guest keeps the same reading of the
official CLI's output as the legacy panel.
"""

import http.client
import json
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

from browserlogin import (
    Login,
    LoginError,
    ProxyBridge,
    capture_login_auth_url,
    classify_paste,
    guest_lang,
    guest_timezone,
    login_auth_code,
    login_auth_url,
    page_reference,
    BrowserSession,
    auth_state,
    verification_code,
    valid_email,
    valid_mail_link,
    ws_frame,
    ws_parse,
)
from gateway import start_gateway
from proxyenv import write as write_proxy
from runtime import Failure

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
        self.assertEqual(
            login_auth_url(f"Browser didn't open? {URL}\nPaste code"), URL
        )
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
        self.assertEqual(login_auth_url("https://claude.ai/oauth/authorize?z-short"), "")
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
        self.assertEqual(classify_paste(" oauth-code#state "), ("code", "oauth-code#state"))

    def test_a_magic_link_is_something_the_guest_browser_must_open(self):
        self.assertEqual(classify_paste(MAGIC_LINK), ("link", MAGIC_LINK))
        self.assertEqual(
            classify_paste("https://claude.ai/login?code=abc"), ("link", "https://claude.ai/login?code=abc")
        )

    def test_a_short_code_is_typed_into_the_login_page(self):
        self.assertEqual(classify_paste("123456"), ("page", "123456"))
        self.assertEqual(classify_paste("A1B2-C3"), ("page", "A1B2-C3"))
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
        shown = (
            "AbCdEfGhIjKlMnOpQrStUvWxYz012345"
            "#ZyXwVuTsRqPoNmLkJiHgFeDcBa987654"
        )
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

    def test_a_plain_http_request_is_forwarded_in_the_exit_s_own_form(self):
        upstream = FakeExit("socks")
        self.addCleanup(upstream.close)
        bridge = ProxyBridge(upstream.url("socks5h")).start()
        self.addCleanup(bridge.close)
        client = socket.create_connection(bridge.address, timeout=10)
        self.addCleanup(client.close)
        client.sendall(
            b"GET http://example.test/path?q=1 HTTP/1.1\r\nHost: example.test\r\n\r\n"
        )
        # A SOCKS exit gets an origin-form request; the fake one echoes it.
        self.assertTrue(
            client.recv(4096).startswith(b"GET /path?q=1 HTTP/1.1\r\n")
        )
        self.assertEqual(upstream.targets, [("example.test", 80, 3)])

    def test_an_http_exit_keeps_the_absolute_uri_and_the_credential(self):
        upstream = FakeExit("http")
        self.addCleanup(upstream.close)
        bridge = ProxyBridge(upstream.url("http")).start()
        self.addCleanup(bridge.close)
        client = socket.create_connection(bridge.address, timeout=10)
        self.addCleanup(client.close)
        client.sendall(
            b"GET http://example.test/path HTTP/1.1\r\nHost: example.test\r\n\r\n"
        )
        # No CONNECT for plain HTTP: the absolute URI goes to the exit itself.
        self.assertTrue(client.recv(64).startswith(b"HTTP/1.1 200 OK"))
        head = upstream.requests[0]
        self.assertTrue(head.startswith("GET http://example.test/path HTTP/1.1"))
        self.assertIn("Proxy-Authorization: Basic ", head)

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


class WebSocketTests(unittest.TestCase):
    def test_a_client_frame_carries_its_mask_and_round_trips(self):
        frame = ws_frame("hello")
        self.assertEqual(frame[0], 0x81)
        self.assertTrue(frame[1] & 0x80)
        self.assertEqual(ws_parse(frame), (True, 0x1, b"hello", b""))

    def test_both_extended_payload_lengths_round_trip(self):
        for size in (0, 1, 125, 126, 4096, 70000):
            with self.subTest(size=size):
                payload = "x" * size
                final, opcode, data, rest = ws_parse(ws_frame(payload, mask=b"\1\2\3\4"))
                self.assertTrue(final)
                self.assertEqual(opcode, 1)
                self.assertEqual(data, payload.encode())
                self.assertEqual(rest, b"")

    def test_an_incomplete_frame_waits_for_the_next_chunk(self):
        frame = ws_frame("devtools")
        for cut in range(1, len(frame)):
            with self.subTest(cut=cut):
                self.assertIsNone(ws_parse(frame[:cut]))
        self.assertEqual(ws_parse(frame[:4] + frame[4:])[2], b"devtools")

    def test_an_unmasked_server_frame_is_read_as_it_is(self):
        frame = bytes([0x81, 2]) + b"hi"
        self.assertEqual(ws_parse(frame), (True, 0x1, b"hi", b""))


# -- the login state machine ------------------------------------------------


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
        return {"title": "Claude", "url": "https://claude.ai/login", "fields": [], "buttons": [], "text": ""}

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

    def test_start_returns_the_authorize_url_without_a_browser(self):
        state = self.login.start(EMAIL)
        self.assertTrue(state["active"])
        self.assertEqual(state["url"], SHORT)
        self.assertFalse(state["loggedIn"])
        # The authorize URL never carries the email, a key or a credential.
        self.assertLessEqual(
            set(state), {"state", "active", "url", "hint", "loggedIn", "page"}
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
            self.login.submit(MAGIC_LINK)
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("code#state", str(caught.exception))
        self.assertEqual(self.browser.applied, [])

    def test_a_code_is_only_the_cli_code_not_a_page_code(self):
        self.login.start(EMAIL)
        self.await_state("awaiting_code")
        with self.assertRaises(Failure) as caught:
            self.login.submit("123456")
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(self.browser.applied, [])

    def test_a_bare_code_is_completed_with_the_authorize_state(self):
        self.login.start(EMAIL)
        self.await_state("awaiting_code")
        self.login.url = SHORT + "&state=state"
        done = self.login.submit("oauth-code")
        self.assertEqual(done["state"], "done")
        self.assertTrue(done["loggedIn"])

    def test_a_callback_link_from_another_login_is_refused(self):
        self.login.start(EMAIL)
        self.await_state("awaiting_code")
        self.login.url = SHORT + "&state=state"
        with self.assertRaises(Failure) as caught:
            self.login.submit("oauth-code#other-state")
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("state", str(caught.exception))
        # The login is still waiting: the right callback now completes it.
        done = self.login.submit("oauth-code#state")
        self.assertEqual(done["state"], "done")
        self.assertTrue(done["loggedIn"])

    def test_a_pasted_code_or_callback_link_goes_straight_to_the_cli(self):
        for raw in ("oauth-code#state", f"{CALLBACK}?code=oauth-code&state=state"):
            with self.subTest(raw=raw[:40]):
                browser = FakeBrowser()
                login = self.make(browser, name=f"claude-{len(raw)}")
                login.start(EMAIL)
                self.await_state("awaiting_code", login)
                done = login.submit(raw)
                self.assertEqual(done["state"], "done")
                self.assertTrue(done["loggedIn"])
                self.assertEqual(browser.applied, [])

    def test_a_bound_exit_reaches_the_login_only_through_its_environment(self):
        write_proxy(PROXY, self.home)
        self.login.start(EMAIL)
        self.assertEqual(self.spawn_args()["env"]["HTTPS_PROXY"], PROXY)
        self.assertEqual(self.login.proxy, PROXY)
        # The credential is never handed back through the state reply.
        self.assertNotIn("slot-pass", json.dumps(self.login.state()))

    def test_without_an_email_the_cli_runs_plain_auth_login(self):
        state = self.login.start("")
        self.assertTrue(state["active"])
        self.assertEqual(state["url"], SHORT)
        self.await_state("awaiting_code")
        args = self.spawn_args()
        self.assertEqual(args["args"], ["auth", "login"])
        done = self.login.submit("oauth-code#state")
        self.assertEqual(done["state"], "done")
        self.assertTrue(done["loggedIn"])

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
                    self.login.submit(raw)
                self.assertEqual(caught.exception.code, 400)
        self.assertTrue(self.login.state()["active"])

    def test_a_login_that_was_never_started_cannot_be_completed(self):
        with self.assertRaises(Failure) as caught:
            self.login.submit("oauth-code#state")
        self.assertEqual(caught.exception.code, 409)

    def test_a_bad_code_ends_the_attempt_with_an_error(self):
        login = self.make(FakeBrowser(), name="claude-refused")
        login.start(EMAIL)
        self.await_state("awaiting_code", login)
        login.submit("other-code#state")
        state = self.await_state("error", login)
        self.assertFalse(state["loggedIn"])
        self.assertFalse(state["active"])
        self.assertIsNone(state["url"])

    def test_an_expired_login_releases_the_browser_and_the_cli(self):
        self.login.start(EMAIL)
        self.await_state("awaiting_code")
        self.login.expires = time.monotonic() - 1
        state = self.login.state()
        self.assertEqual(state["state"], "error")
        self.assertIn("超时", state["message"])
        self.assertFalse(state["active"])
        with self.assertRaises(Failure) as caught:
            self.login.submit("oauth-code#state")
        self.assertEqual(caught.exception.code, 409)

    def test_a_new_login_replaces_the_previous_browser(self):
        self.login.start(EMAIL)
        self.await_state("awaiting_code")
        second = self.login.start(EMAIL)
        self.assertEqual(second["url"], SHORT)
        self.await_state("awaiting_code")

    def test_a_guest_without_a_browser_still_accepts_a_code(self):
        login = Login(home=self.home, command=[str(self.cli)])
        self.addCleanup(login.close)
        with mock.patch("browserlogin.browser_available", return_value=False):
            started = login.start(EMAIL)
        self.assertTrue(started["active"])
        self.assertEqual(started["url"], SHORT)
        self.await_state("awaiting_code", login)
        self.assertEqual(login.submit("oauth-code#state")["state"], "done")

    def test_a_cli_without_a_status_command_falls_back_to_its_credential(self):
        browser = FakeBrowser()
        login = self.make(browser, name="claude-min", status="False")
        self.assertFalse(login.start(EMAIL)["loggedIn"])
        self.await_state("awaiting_code", login)
        done = login.submit(f"{CALLBACK}?code=oauth-code&state=state")
        self.assertTrue(done["loggedIn"])

    def test_an_unreadable_proxy_binding_is_refused(self):
        file = self.home / ".config" / "orbit" / "proxy"
        file.parent.mkdir(parents=True, mode=0o700)
        file.write_text("not a proxy\n")
        file.chmod(0o600)
        with self.assertRaises(Failure) as caught:
            self.login.start(EMAIL)
        self.assertEqual(caught.exception.code, 503)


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
        self.assertEqual(state, {"state": "idle", "active": False, "url": None, "loggedIn": False})

        status, started = self.request("POST", "/v1/login", {"email": EMAIL})
        self.assertEqual(status, 200)
        self.assertTrue(started["active"])
        self.assertEqual(started["url"], SHORT)
        self.assertIn(started["state"], ("starting", "awaiting_code"))
        self.await_state("awaiting_code")
        # No browser is opened: the owner pastes the code#state themselves.
        self.assertIsNone(self.browser.email)

        status, done = self.request(
            "POST", "/v1/login/code", {"code": f"{CALLBACK}?code=oauth-code&state=state"}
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
        status, payload = self.request("POST", "/v1/login/code", {"code": "code#state"})
        self.assertEqual(status, 409)
        self.expect_error(409, payload)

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


if __name__ == "__main__":
    unittest.main()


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
        text = "Enter this verification code where you first tried to sign in\n\n 004242\n"
        self.assertEqual(verification_code(text), "004242")


class SubmitEmailRetryTests(unittest.TestCase):
    """A click swallowed by a hydrating form must not end the attempt."""

    def make(self):
        session = BrowserSession.__new__(BrowserSession)
        session.devtools = mock.Mock()
        session.devtools.evaluate = mock.Mock()
        return session

    def test_the_click_is_repeated_until_the_mail_step_shows(self):
        session = self.make()
        calls = {"n": 0}

        def evaluate(script):
            calls["n"] += 1
            if calls["n"] == 1:
                return "filled"           # the email field is there
            if calls["n"] == 2:
                return "clicked"          # first click: swallowed by the page
            return "yes"                  # afterwards the code field exists

        session.devtools.evaluate = mock.Mock(side_effect=evaluate)
        with mock.patch("browserlogin.time.sleep", lambda _s: None), mock.patch(
            "browserlogin.EMAIL_SUBMIT_WAIT", 5.0
        ):
            outcome = session._submit_email("a@example.com")
        self.assertEqual(outcome, "submitted")
        self.assertGreaterEqual(session.devtools.evaluate.call_count, 2)

    def test_an_absent_field_is_still_reported_as_absent(self):
        session = self.make()
        session.devtools.evaluate = mock.Mock(return_value="absent")
        with mock.patch("browserlogin.time.sleep", lambda _s: None), mock.patch(
            "browserlogin.EMAIL_SUBMIT_WAIT", 0.0
        ):
            self.assertEqual(session._submit_email("a@example.com"), "absent")


class AuthStateTests(unittest.TestCase):
    """`state` is read from the authorize URL to match a pasted callback link."""

    def test_state_is_read_from_the_authorize_url(self):
        url = "https://claude.com/cai/oauth/authorize?client_id=x&state=abc123&login_hint=a%40b.cv"
        self.assertEqual(auth_state(url), "abc123")

    def test_no_state_is_empty(self):
        self.assertEqual(auth_state("https://claude.ai/oauth/authorize?z-abc"), "")
        self.assertEqual(auth_state(""), "")
        self.assertEqual(auth_state(None), "")
