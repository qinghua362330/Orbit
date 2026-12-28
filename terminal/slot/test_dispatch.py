"""Native dispatch is independent of guest power, login and client key state."""

import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import admission
import resident
import test_recovery
from gateway import Failure, Gateway
from schema import digest
from test_admission import wire
from test_gateway import A, assistant, result, user

ENDPOINT = "/v1/dispatch"


class DispatchTests(test_recovery.OfflineHistoryCase):
    def restart(self):
        if self.g:
            self.g.server_close()
        self.g = Gateway(
            [A], None, 0, 60,
            history_dir=self.root,
            expected_proxy=None,
            official=Mock(),
        )
        self.g.resident = self.owner
        self.g.pool = resident.ResidentPool()
        self.g.pool.check_memory(8000)
        self.g.refresh_after = float("inf")

    def request(self, msg):
        req = self.messages_request([user(msg)])
        req.admission = admission.parse([wire()])
        return req

    def edit(self, enabled, revision=None):
        if revision is None:
            revision = self.g.admin_request(ENDPOINT)["revision"]
        return self.g.admin_request(
            ENDPOINT, json.dumps({"enabled": enabled, "revision": revision}).encode()
        )

    def test_disabled_survives_restart_but_an_old_panel_cannot_update_it(self):
        self.assertTrue(self.g.admin_request(ENDPOINT)["enabled"])
        paused = self.edit(False)
        self.assertFalse(paused["enabled"])
        self.restart()
        with self.assertRaises(Failure) as err:
            self.edit(True, paused["revision"])
        self.assertEqual(err.exception.code, 409)
        self.assertFalse(self.g.admin_request(ENDPOINT)["enabled"])
        with self.assertRaises(Failure) as blocked:
            self.g.claim(self.owner, self.request("no"))
        self.assertEqual(blocked.exception.code, 403)
        self.assertFalse(self.g.running)
        self.assertFalse(hasattr(self.g, "_admission_rpm"))
        self.edit(True)
        self.restart()
        self.g.claim(self.owner, self.request("yes"))
        self.assertEqual(len(self.g.running), 1)

    def test_malformed_input_or_db_error_does_not_change_the_switch(self):
        before = self.g.admin_request(ENDPOINT)
        for packet in [
            b'{"revision":1,"revision":2,"enabled":false}',
            b'{"enabled":true,"revision":0}',
            b'{"enabled":0,"revision":3}',
            b'{"enabled":true,"revision":true}',
            b'{"enabled":true,"revision":1,"slot":"elsewhere"}',
            b"[]", b"null", b'{"enabled":true}', b"{",
        ]:
            with self.subTest(packet=packet), self.assertRaises(Failure) as err:
                self.g.admin_request(ENDPOINT, packet)
            self.assertEqual(err.exception.code, 400)
        self.g.archive.conn.execute("PRAGMA query_only=ON")
        with self.assertRaises(Failure) as err:
            self.edit(False)
        self.assertEqual(err.exception.code, 503)
        self.assertEqual(self.g.admin_request(ENDPOINT), before)
        self.g.archive.conn.execute("PRAGMA query_only=OFF")

    def test_conflicting_panel_edits_have_one_winner(self):
        revision = self.g.admin_request(ENDPOINT)["revision"]

        def change(_):
            try:
                self.edit(False, revision)
                return 200
            except Failure as exc:
                return exc.code

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(change, range(12)))
        self.assertEqual(results.count(200), 1)
        self.assertEqual(results.count(409), 11)
        self.assertFalse(self.g.admin_request(ENDPOINT)["enabled"])

    def test_pause_does_not_kill_or_consume_a_waiting_tool(self):
        req = self.request("pending")
        waiting = self.g.claim(self.owner, req)
        key = "toolu_" + "a" * 32
        waiting.pending = {key: None}
        waiting.terminal = Mock()
        waiting.terminal.process.poll.return_value = None
        waiting.events = Mock()
        reply = {"content": [test_recovery.HistoryImportTests.call(key)]}
        self.g.keep(waiting, req, reply)
        active = self.g.claim(self.owner, self.request("another"))
        self.edit(False)
        self.assertIn(active, self.g.running)
        self.assertEqual(self.g.overview(self.owner)["seats"]["occupied"], 2)
        self.assertNotIn("seats", self.g.overview(digest("other")))
        self.assertNotIn("dispatch", self.g.overview(digest("other")))
        with self.assertRaises(Failure) as stopped:
            self.g.claim(self.owner, self.request("new"))
        self.assertEqual(stopped.exception.code, 403)
        for tool_id in ("toolu_" + "f" * 32, key, key):
            followup = self.messages_request(
                [*req.messages, assistant(reply), result(tool_id, "reply")]
            )
            if tool_id != key or waiting in self.g.running:
                with self.assertRaises(Failure) as err:
                    self.g.claim(self.owner, followup)
                self.assertEqual(err.exception.code, 409)
            else:
                self.assertIs(self.g.claim(self.owner, followup), waiting)
        self.assertEqual(self.g.overview(self.owner)["seats"]["occupied"], 2)

    def test_seats_exclude_standby_and_hide_old_limits(self):
        standby = self.g.claim(
            self.owner, self.request("warm"), preparing=True, standby=True
        )
        self.assertEqual(self.g.overview(self.owner)["seats"], {"occupied": 0, "limit": None})
        self.g.drop(standby)
        claimed = self.g.claim(self.owner, self.request("one"))
        seats = self.g.overview(self.owner)["seats"]
        self.assertEqual(seats["occupied"], 1)
        self.assertGreater(seats["limit"], 0)
        self.g.login_epoch += 1
        self.assertIsNone(self.g.overview(self.owner)["seats"]["limit"])
        self.g.drop(claimed)
        self.assertEqual(self.g.overview(self.owner)["seats"]["occupied"], 0)

    def test_subscription_week_reset_is_memory_only_and_fresh(self):
        self.assertIsNone(self.g.window_reset())
        sample = {"status": "ok", "stale": False, "seven_day": {"resets_at": 1234}}
        with patch.object(self.g, "_capacity", return_value={"quota": sample}):
            self.assertEqual(self.g.window_reset(), 1234)
            sample["stale"] = True
            self.assertIsNone(self.g.window_reset())
            sample.update(status="signed_out", stale=False)
            self.assertIsNone(self.g.window_reset())
