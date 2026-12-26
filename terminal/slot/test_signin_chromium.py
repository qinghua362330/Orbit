"""Opt-in real browser tests, synthetic HTML only. No network, accounts or mail."""

import base64
import contextlib
import http.client
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import signin_browser as sb
from test_browserlogin import (
    CALLBACK,
    CLI,
    CREDENTIALS,
    EMAIL,
    MAGIC_LINK,
    SHORT,
    gateway,
)

EXECUTABLE = os.environ.get("ORBIT_TEST_CHROMIUM")
AUTH = SHORT + "&state=state"
MAIL = MAGIC_LINK + ":" + "b" * 28
LOGIN_HTML = """
<!doctype html><html><body>
<input type=email><button onclick="throw Error('wrong provider')">Continue with Google</button>
<button id=send>Continue with email</button>
<script>
document.getElementById('send').onclick=()=>{
 if(document.querySelector('input').value!=='owner@example.test') return;
 localStorage.started='yes';
 document.body.innerHTML='<p>Check your email</p><input autocomplete="one-time-code"><button>Verify</button>';
 document.querySelector('button').onclick=()=>{
   if(document.querySelector('input').value==='123456') location.assign('__CALLBACK__');
 };
};
window.onstorage=e=>{if(e.key==='confirmed' && e.newValue==='yes') location.assign('__CALLBACK__');};
</script></body></html>
""".replace("__CALLBACK__", CALLBACK + "?code=oauth-code&state=state")
MAIL_HTML = """
<!doctype html><html><body>One moment
<script>
if (localStorage.started==='yes' && location.hash==='__HASH__') localStorage.confirmed='yes';
</script></body></html>
""".replace("__HASH__", "#" + MAIL.split("#")[1])


class OfflineChrome(sb.Chromium):
    """Serve every navigation from an in-memory response with the real origin.
    A dead proxy also blocks traffic before interception is enabled.
    """

    def __init__(self, root):
        super().__init__(root, "http://127.0.0.1:1", "en-US", "UTC", EXECUTABLE)
        self.html = LOGIN_HTML
        self.urls = []
        self.fixture_id = 100000

    def tab(self):
        tab = super().tab()
        self.call("Fetch.enable", tab, patterns=[{"urlPattern": "*"}])
        return tab

    def _receive(self, deadline):
        event = super()._receive(deadline)
        if event.get("method") == "Fetch.requestPaused":
            info = event["params"]
            url = info["request"]["url"]
            if info["resourceType"] == "Document":
                self.urls.append(url.split("?")[0].split("#")[0])
            html = {
                "https://claude.com/app-unavailable-in-region": "<html>Region unavailable</html>",
                AUTH: self.html,
                "https://claude.ai/magic-link": MAIL_HTML,
                CALLBACK + "?code=oauth-code&state=state": "<html>Done</html>",
            }.get(url.split("#")[0])
            self.fixture_id += 1
            self._write(
                {
                    "id": self.fixture_id,
                    "sessionId": event["sessionId"],
                    "method": "Fetch.fulfillRequest",
                    "params": {
                        "requestId": info["requestId"],
                        "responseCode": 200 if html else 404,
                        "responseHeaders": [
                            {
                                "name": "Content-Type",
                                "value": "text/html; charset=utf-8",
                            }
                        ],
                        "body": base64.b64encode((html or "").encode()).decode(),
                    },
                },
                deadline,
            )
        return event


class OfflineSession(sb.BrowserSession):
    def __init__(self, html=LOGIN_HTML):
        super().__init__()
        self.html = html

    def launch(self):
        root = self.resources.enter_context(tempfile.TemporaryDirectory())
        self.client = self.resources.enter_context(
            contextlib.closing(OfflineChrome(root))
        )
        self.client.html = self.html
        self.original = self.client.tab()


@unittest.skipUnless(EXECUTABLE, "set ORBIT_TEST_CHROMIUM to a sandboxed test browser")
class BrowserTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(sb, "BROWSER_WAIT", 6))

    def test_01_gateway_to_browser_to_cli_end_to_end(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        home = root / "slot"
        home.mkdir()
        cli = root / "fake-cli"
        cli.write_text(
            CLI.replace("__PYTHON__", sys.executable)
            .replace("__STATUS__", "True")
            .replace("__URL__", AUTH)
            .replace("__CODE__", "oauth-code#state")
            .replace("__CREDENTIALS__", json.dumps(CREDENTIALS))
        )
        cli.chmod(0o700)
        browser = OfflineSession()
        server = self.enterContext(gateway(home, cli, browser))

        def request(path="", body=None):
            with contextlib.closing(
                http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
            ) as conn:
                conn.request(
                    "POST" if body else "GET",
                    "/v1/login" + path,
                    json.dumps(body) if body else None,
                    {"x-api-key": "fixture-key", "Content-Type": "application/json"},
                )
                with conn.getresponse() as res:
                    payload = res.read().decode()
                    self.assertEqual(res.status, 200, payload)
                    self.assertEqual(res.getheader("Cache-Control"), "no-store")
                    for sensitive in (
                        MAIL,
                        AUTH,
                        "oauth-code",
                        "accessToken",
                        "refreshToken",
                    ):
                        self.assertNotIn(sensitive, payload)
                    return json.loads(payload)

        def wait(phase):
            until = time.monotonic() + 22
            while time.monotonic() < until:
                state = request()
                if state["state"] == phase:
                    return state
                self.assertNotIn(state["state"], ["needs_user", "error"], state)
                time.sleep(0.1)
            self.fail("timed out before " + phase)

        self.assertTrue(request()["browserAvailable"])
        response = request(body={"email": EMAIL, "browser": True})
        waiting = wait("awaiting_mail")
        self.assertEqual(response["attempt"], waiting["attempt"])
        request("/code", {"code": MAIL, "attempt": waiting["attempt"]})
        done = wait("done")
        self.assertTrue(done["loggedIn"])
        self.assertFalse(done["active"])
        self.assertEqual(done["email"], EMAIL)
        self.assertNotIn("attempt", done)
        self.assertTrue(browser.stopped.is_set())
        self.assertFalse(server.running)
        self.assertFalse(server.saved)
        self.assertEqual(
            browser.client.urls,
            [
                "https://claude.ai/oauth/authorize",
                "https://claude.ai/magic-link",
                CALLBACK,
            ],
        )

    def test_same_context_new_tab_preserves_the_waiting_form(self):
        with contextlib.closing(OfflineSession()) as session:
            session.start(AUTH, EMAIL)
            session.apply("link", MAIL)
            self.assertNotEqual(session.original, session.mail_tab)
            self.assertEqual(
                session.wait_for_code(time.monotonic() + 6), "oauth-code#state"
            )
            self.assertEqual(
                session.client.urls,
                [
                    "https://claude.ai/oauth/authorize",
                    "https://claude.ai/magic-link",
                    CALLBACK,
                ],
            )
        self.assertIsNotNone(session.client.process.poll())

    def test_typed_mail_code_stays_in_the_first_tab(self):
        with contextlib.closing(OfflineSession()) as session:
            session.start(AUTH, EMAIL)
            session.apply("page", "123456")
            self.assertEqual(
                session.wait_for_code(time.monotonic() + 6), "oauth-code#state"
            )
            self.assertIsNone(session.mail_tab)

    def test_region_restriction_and_unknown_verification_do_not_send_mail(self):
        with contextlib.closing(OfflineSession()) as session:
            session.launch()
            session.client.navigate(
                session.original, "https://claude.com/app-unavailable-in-region"
            )
            with self.assertRaises(sb.RegionUnavailable):
                session._action(session.original)
        for html in (
            '<form action="https://example.invalid">' + LOGIN_HTML,
            '<p>Enter the code</p><input autocomplete="one-time-code">',
        ):
            with contextlib.closing(OfflineSession(html)) as session:
                session.launch()
                session.client.navigate(session.original, AUTH)
                time.sleep(0.25)
                with self.assertRaises(sb.LoginError):
                    session._action(session.original, "emailFill", EMAIL)
                self.assertEqual(
                    session.client.evaluate(
                        session.original, "document.querySelector('input').value"
                    ),
                    "",
                )

    def test_does_not_interact_with_consent_or_challenge(self):
        for extra in ("<button>Authorize</button>", "<p>Verify you are human</p>"):
            with (
                self.subTest(extra=extra),
                contextlib.closing(OfflineSession(LOGIN_HTML + extra)) as session,
            ):
                with self.assertRaises(sb.LoginError):
                    session.start(AUTH, EMAIL)
                self.assertEqual(
                    session.client.evaluate(
                        session.original, "document.querySelector('input').value"
                    ),
                    "",
                )


if __name__ == "__main__":
    unittest.main()
