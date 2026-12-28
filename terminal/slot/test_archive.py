"""Local, network-free session lifecycle tests. No CLI or model is used."""

import copy
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from archive import Archive
from gateway import MAX_SESSIONS, Gateway, selectors
from resident import ResidentPool
from runtime import Failure
from schema import Request, digest
from test_gateway import ALMA_BASH, TOOL, A, B, assistant, result, user

REPLY = {"content": [{"type": "text", "text": "answer-should-not-be-indexed"}]}
OWNER = digest(A)
OTHER = digest(B)


def request(text, *, history=(), **kwargs):
    req = Request(
        {
            "model": "sonnet",
            "max_tokens": 512,
            "messages": [*history, user(text)],
            **kwargs,
        }
    )
    req.path = "/v1/messages"
    req.previous_id = req.response_id = None
    req.chat = False
    return req


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.object(ThreadingHTTPServer, "__init__", return_value=None)
        )
        self.enterContext(patch.object(ThreadingHTTPServer, "server_close"))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "history"
        self.db = self.root / "demo" / "index.sqlite3"
        self.g = None
        self.restart()
        self.addCleanup(lambda: self.g.server_close())

    def restart(self):
        if self.g:
            self.g.server_close()
        self.g = Gateway([A, B], "http://127.0.0.1:1", 0, 60, history_dir=self.root)

    def finish(self, text, owner=OWNER, sid=None, name="", **opts):
        req = request(text, **opts)
        if name:
            with patch("runtime.Slot.launch"):
                sid = self.g.prepare_session(owner, {"name": name})["id"]
        slot = self.g.claim(owner, req, sid, request_id="req_" + "d" * 32)
        self.g.keep(slot, req, REPLY)
        return slot

    def blocked(self, req, sid=None, owner=OWNER, code=409):
        with self.assertRaises(Failure) as error:
            self.g.claim(owner, req, sid)
        self.assertEqual(error.exception.code, code)
        return str(error.exception)

    def test_waiting_turn_does_not_follow_a_login_change(self):
        sid = self.finish("old account").id
        self.restart()
        pool = self.g.pool = ResidentPool()
        with (
            patch.object(pool, "has_room", side_effect=[False, True]),
            patch.object(
                pool.changed,
                "wait",
                side_effect=lambda _: self.g._refresh_signed_in_standby(),
            ) as wait,
        ):
            self.blocked(request("continue"), sid=sid)
        wait.assert_called_once()
        self.assertFalse(self.g.running)
        self.assertEqual(self.g.archive.lookup(OWNER, sid)["phase"], "ready")

    def test_affinity_disambiguates_matching_histories_after_restart(self):
        names = ("x-session-id", "x-conversation-id", "x-claude-code-session-id")
        label_text = "external-label-must-not-be-stored"

        def affinity(name, value, owner=OWNER):
            headers = Message()
            headers[name] = value
            identity, tag = selectors(headers, owner)
            self.assertIsNone(identity)
            return tag

        keys = [affinity(n, label_text) for n in names]
        self.assertEqual(len(set(keys)), 1)
        self.assertNotEqual(keys[0], affinity(names[0], label_text, OTHER))
        matching = []
        for label in (label_text, "conv-2"):
            req = request("same input")
            req.affinity = affinity(names[1], label)
            slot = self.g.claim(OWNER, req)
            self.g.keep(slot, req, REPLY)
            matching.append(slot.id)
        self.assertNotEqual(*matching)
        self.restart()
        for item in self.db.parent.glob("index.sqlite3*"):
            self.assertNotIn(label_text.encode(), item.read_bytes())
        history = [user("same input"), assistant(REPLY)]
        req = request("return", history=history)
        self.blocked(req)
        req.affinity = affinity(names[0], "not-my-label")
        self.blocked(req)
        req.affinity = keys[0]
        self.blocked(req, owner=OTHER)
        restored = self.g.claim(OWNER, req)
        self.assertEqual(restored.id, matching[0])
        self.g.keep(restored, req, REPLY)
        # A new stateless request must not inherit an old transcript.
        fresh = request("no history")
        fresh.affinity = keys[0]
        clean = self.g.claim(OWNER, fresh)
        self.assertNotIn(clean.id, matching)
        self.g.keep(clean, fresh, REPLY)

    def test_short_delivery_requires_exact_batch_owner_label_and_a_single_live_process(
        self,
    ):
        self.g.mode = self.g.archive.mode = "live"
        label = digest("same thread")
        group = ["toolu_" + letter * 32 for letter in ("a", "b", "c", "d")]

        def pending(prompt, keys):
            req = request(prompt, tools=[TOOL])
            req.affinity = label
            slot = self.g.claim(OWNER, req)
            slot.pending = dict.fromkeys(keys)
            slot.terminal = Mock()
            slot.terminal.process.poll.return_value = None
            slot.events = Mock()
            self.g.keep(
                slot,
                req,
                {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": key,
                            "name": TOOL["name"],
                            "input": {"id": str(i)},
                        }
                        for i, key in enumerate(keys)
                    ]
                },
            )
            return slot

        def response(keys, **opts):
            blocks = [result(key, "done")["content"][0] for key in keys]
            req = request(blocks, tools=[TOOL], **opts)
            req.affinity = label
            return req

        a, b, c, d = group
        one = pending("a", [a, b])
        two = pending("b", [c, d])
        self.blocked(response([a, b]), owner=OTHER)
        self.blocked(response([a, b]), sid=two.id)
        self.blocked(response([a, b], history=[user("other"), assistant(REPLY)]))
        self.blocked(response([a, b], system="new"))
        self.blocked(response([a, b], metadata={"user_id": "other"}))
        self.blocked(response([a]))
        self.blocked(response([a, c]))
        self.blocked(response([a, b, d]))
        for key, val in (
            ("affinity", None),
            ("affinity", digest("other")),
            ("path", "/v1/responses"),
            ("prompt", "also run this"),
            ("tokens", 1024),
            ("previous_id", "resp_missing"),
        ):
            req = response([a, b])
            setattr(req, key, val)
            self.blocked(req)
        for key, value in (
            ("login_epoch", one.login_epoch - 1),
            ("pending_search", ((), None, None)),
            ("pending_programs", {a: "srvtoolu_abc"}),
            ("phase", "delivering"),
        ):
            with patch.object(one, key, value):
                self.blocked(response([a, b]))
        with patch.object(two, "pending", one.pending.copy()):
            self.blocked(response([a, b]))
        with patch.object(one, "pending", {"toolu_legacy": None}):
            self.blocked(response(["toolu_legacy"]))
        self.assertEqual((one.phase, two.phase), ("waiting_tool", "waiting_tool"))

        def deliver(_):
            req = response([b, a])
            try:
                return self.g.claim(OWNER, req), req
            except Failure as err:
                self.assertEqual(err.code, 409)
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            accepted = [r for r in pool.map(deliver, range(8)) if r is not None]
        ((winner, req),) = accepted
        self.assertIs(winner, one)
        self.assertEqual((one.phase, two.phase), ("delivering", "waiting_tool"))
        one.pending.clear()
        self.g.keep(one, req, REPLY)
        self.blocked(response([a, b]))
        two.deadline = 0
        self.blocked(response([c, d]))
        self.restart()
        self.g.mode = self.g.archive.mode = "live"
        self.blocked(response([a, b]))
        self.blocked(response([c, d]))

    def test_label_validation_and_internal_selector(self):
        identity = self.finish("original").id
        for name, value, valid in (
            ("x-session-id", identity, True),
            ("x-session-id", "x" * 129, False),
            ("x-claude-code-session-id", "a/b", False),
            ("x-conversation-id", "", False),
            ("x-session-id", "a b", False),
        ):
            headers = Message()
            headers[name] = value
            if valid:
                self.assertEqual(selectors(headers, OWNER), (identity, None))
            else:
                with self.assertRaises(ValueError):
                    selectors(headers, OWNER)
        for key in ("x-session-id", "x-conversation-id"):
            headers = Message()
            headers["x-session-id"] = "a"
            headers[key] = "b"
            with self.assertRaises(ValueError):
                selectors(headers, OWNER)

    def test_existing_v1_row_can_resume_after_affinity_column_added(self):
        old = self.finish("migrated")
        self.g.archive.conn.execute("ALTER TABLE conversations DROP COLUMN affinity")
        self.restart()
        restored = self.finish("kept", sid=old.id)
        self.assertIsNone(restored.affinity)
        self.assertEqual(restored.turns, 2)

    def test_opaque_blocks_may_be_omitted_but_not_replaced_or_used_as_a_selector(self):
        req = request("same question")
        a = {"type": "text", "text": "one"}
        b = {"type": "text", "text": "two"}
        hidden = {"type": "thinking", "thinking": "private", "signature": "signed"}
        redacted = {"type": "redacted_thinking", "data": "hidden"}
        reply = {"content": [hidden, a, redacted, b]}
        slot = self.g.claim(OWNER, req)
        self.g.keep(slot, req, reply)
        visible = [user("same question"), assistant({"content": [a, b]})]
        follow = request("next", history=visible)
        self.blocked(follow, owner=OTHER)
        self.blocked(request("next", history=visible, system="different"), slot.id)
        self.blocked(
            request(
                "next",
                history=[visible[0], {"role": "assistant", "content": "one two"}],
            ),
            slot.id,
        )
        changed = {**hidden, "signature": "not-original"}
        self.blocked(
            request(
                "next",
                history=[visible[0], assistant({"content": [changed, a, redacted, b]})],
            ),
            slot.id,
        )
        self.restart()
        next_slot = self.g.claim(OWNER, follow)
        self.assertEqual(next_slot.id, slot.id)
        self.g.keep(next_slot, follow, REPLY)
        self.restart()
        again = request("another", history=[*visible, user("next"), assistant(REPLY)])
        self.assertEqual(self.g.claim(OWNER, again).id, slot.id)

    def test_ambiguous_visible_prefix_never_selects_the_newest_session(self):
        req = request("q")
        ids = []
        for signature in ("first", "second"):
            slot = self.g.claim(OWNER, req)
            ids.append(slot.id)
            self.g.keep(
                slot,
                req,
                {
                    "content": [
                        {"type": "thinking", "thinking": "x", "signature": signature},
                        *REPLY["content"],
                    ]
                },
            )
        self.restart()
        follow = request("next", history=[user("q"), assistant(REPLY)])
        self.assertIn("Multiple", self.blocked(follow))
        self.assertEqual(self.g.claim(OWNER, follow, ids[0]).id, ids[0])

    def test_visible_digest_is_additive_and_old_gateway_clears_outdated_alias(self):
        original = self.finish("before upgrade")
        db = self.g.archive.conn
        db.execute("DROP TRIGGER clear_old_visibility")
        db.execute("DROP INDEX by_visible_history")
        db.execute("ALTER TABLE conversations DROP COLUMN visible_prefix")
        self.restart()
        req = request("after")
        slot = self.g.claim(OWNER, req, original.id)
        self.g.keep(
            slot,
            req,
            {
                "content": [
                    {"type": "thinking", "thinking": "hidden"},
                    *REPLY["content"],
                ]
            },
        )
        self.assertTrue(slot.visible_prefix)
        db = self.g.archive.conn
        db.execute("UPDATE conversations SET prefix=? WHERE id=?", ("f" * 64, slot.id))
        self.assertIsNone(
            db.execute(
                "SELECT visible_prefix FROM conversations WHERE id=?", (slot.id,)
            ).fetchone()[0]
        )

    def test_latest_signed_alias_migration_ambiguity_and_old_writer(self):
        old = self.finish("legacy")
        db = self.g.archive.conn
        db.execute("DROP TRIGGER clear_old_latest_signed")
        db.execute("DROP INDEX by_latest_signed_history")
        db.execute("ALTER TABLE conversations DROP COLUMN latest_signed_prefix")
        self.restart()
        self.assertIsNone(self.finish("new", sid=old.id).latest_signed_prefix)

        def signed(signature):
            return {
                "content": [
                    {"type": "thinking", "thinking": "private", "signature": signature},
                    *REPLY["content"],
                ]
            }

        ids = []
        for signature in ("one", "two"):
            req = request("first")
            slot = self.g.claim(OWNER, req)
            self.g.keep(slot, req, signed(signature))
            req = request("second")
            slot = self.g.claim(OWNER, req, slot.id)
            self.g.keep(slot, req, signed("latest"))
            self.assertTrue(slot.latest_signed_prefix)
            ids.append(slot.id)
        self.restart()
        history = [
            user("first"),
            assistant(REPLY),
            user("second"),
            assistant(signed("latest")),
        ]
        req = request("continue", history=history)
        self.assertIn("Multiple", self.blocked(req))
        self.blocked(req, owner=OTHER)
        db = self.g.archive.conn
        # A rolled-back gateway advances a transcript without the new column.
        db.execute("UPDATE conversations SET prefix=? WHERE id=?", ("e" * 64, ids[0]))
        self.assertIsNone(self.g.archive.lookup(OWNER, ids[0])["latest_signed_prefix"])
        self.blocked(req, ids[0])
        self.assertEqual(self.g.claim(OWNER, req).id, ids[1])

    def test_stateless_turn_receipt_is_atomic_scoped_and_cleared_on_release(self):
        self.g.mode = "live"
        history = [user("private prior user"), assistant(REPLY)]
        req = request("private latest user", history=history)
        slot = self.g.claim(OWNER, req)
        self.assertTrue(req.import_history)
        self.blocked(request("private latest user", history=history))
        self.blocked(request("private latest user", history=history, system="changed"))
        self.g.keep(slot, req, REPLY)
        self.restart()
        self.g.mode = "live"
        self.blocked(request("private latest user", history=history))
        self.blocked(request("private latest user", history=history, model="opus"))
        other = self.g.claim(OTHER, request("private latest user", history=history))
        self.assertNotEqual(slot.id, other.id)
        self.assertEqual(other.turns, 0)
        self.g.keep(other, request("private latest user", history=history), REPLY)
        for f in self.db.parent.glob("index.sqlite3*"):
            for secret in (
                b"private prior user",
                b"private latest user",
                REPLY["content"][0]["text"].encode(),
            ):
                self.assertNotIn(secret, f.read_bytes())
        self.g.release(OWNER, slot.id)
        receipts = self.g.archive.conn.execute(
            "SELECT session FROM history_inputs"
        ).fetchall()
        self.assertEqual([r[0] for r in receipts], [other.id])
        self.blocked(request("after release"), slot.id)

    def test_interrupted_import_and_failed_receipt_write_never_run_twice(self):
        self.g.mode = "live"
        history = [user("old"), assistant(REPLY)]
        key = request("next", history=history)
        db = self.g.archive.conn
        db.execute("""CREATE TRIGGER fail_write BEFORE INSERT ON history_inputs
            BEGIN SELECT RAISE(ABORT, 'simulated disk error'); END""")
        self.blocked(key, code=503)
        self.assertFalse(db.in_transaction)
        self.assertEqual(
            db.execute("SELECT count(*) FROM conversations").fetchone()[0], 0
        )
        db.execute("DROP TRIGGER fail_write")
        slot = self.g.claim(OWNER, key)
        self.restart()
        self.g.mode = "live"
        self.blocked(key, slot.id)
        self.blocked(request("next", history=history, system="new"))
        self.blocked(request("different turn", history=history, system="new"))

    def test_import_guard_scopes_every_history_key_and_bound_echo(self):
        slot = self.finish("seed")
        store = self.g.archive
        db = store.conn
        req = request("changed settings", model="opus")
        req.affinity = digest("label")
        req.scope_digest = digest("scope")
        req.echo_binding = digest("binding")
        visible, signed, echo, miss = map(digest, ("visible", "signed", "echo", "miss"))
        db.execute(
            """UPDATE conversations SET phase='tool_timeout', visible_prefix=?,
            latest_signed_prefix=?, scope_digest=?, affinity=? WHERE id=?""",
            (visible, signed, req.scope_digest, req.affinity, slot.id),
        )
        db.execute(
            "INSERT INTO history_echoes VALUES (?,?,?,?,?,?,?)",
            (req.echo_binding, echo, slot.prefix, visible, signed, 1, slot.id),
        )
        keys = (
            (slot.prefix, miss),
            (miss, slot.prefix),
            (miss, visible),
            (signed, miss),
            (echo, miss),
        )
        for pair in keys:
            with self.subTest(pair=pair):
                for label in (None, req.affinity):
                    same = copy.copy(req)
                    same.affinity = label
                    with self.assertRaisesRegex(Failure, "Tool handoff") as error:
                        store.check_import(OWNER, same, *pair)
                    self.assertEqual(error.exception.code, 409)
                store.check_import(OTHER, req, *pair)
                for field, value in (
                    ("scope_digest", None),
                    ("scope_digest", miss),
                    ("affinity", miss),
                    ("path", "/v1/responses"),
                ):
                    other = copy.copy(req)
                    setattr(other, field, value)
                    store.check_import(OWNER, other, *pair)
        for binding in (None, miss):
            other = copy.copy(req)
            other.echo_binding = binding
            store.check_import(OWNER, other, echo, miss)
        db.execute("UPDATE conversations SET affinity=NULL")
        with self.assertRaisesRegex(Failure, "Tool handoff"):
            store.check_import(OWNER, req, echo, miss)
        db.execute("UPDATE conversations SET phase='ready'")
        for pair in keys:
            store.check_import(OWNER, req, *pair)

    def test_import_guard_retains_error_order_across_matching_keys(self):
        first = self.finish("first")
        second = self.finish("second")
        db = self.g.archive.conn
        db.execute(
            """UPDATE conversations SET prefix=?,visible_prefix=?,phase='tool_timeout'
            WHERE id=?""",
            ("0" * 64, digest("shared"), first.id),
        )
        db.execute(
            "UPDATE conversations SET phase='turn_interrupted' WHERE id=?", (second.id,)
        )
        with self.assertRaisesRegex(Failure, "Tool handoff"):
            self.g.archive.check_import(
                OWNER, request("next"), second.prefix, digest("shared")
            )

    def test_import_miss_does_not_scan_unrelated_history(self):
        store = self.g.archive
        seed = self.finish("seed")
        db = store.conn
        db.execute(
            """WITH RECURSIVE rows(n) AS (
                VALUES (1) UNION ALL SELECT n+1 FROM rows WHERE n<1000
            )
            INSERT INTO conversations
                (id,owner,version,phase,created,last_use,name,model,tokens,
                 route,profile,prefix,turns,can_chat,resumes)
            SELECT printf('00000000-0000-4000-8000-%012d',n),owner,version,phase,
                   created,last_use,name,model,tokens,route,profile,printf('%064x',n),
                   turns,can_chat,resumes
            FROM rows CROSS JOIN conversations WHERE id=?""",
            (seed.id,),
        )
        # Budget VM instructions instead of wall time or SQLite plan wording.
        # An indexed miss needs only a few hundred even in a large archive.
        db.set_progress_handler(lambda: 1, 2000)
        try:
            store.check_import(OWNER, request("next"), digest("x"), digest("y"))
        finally:
            db.set_progress_handler(None, 0)

    def test_retry_cannot_bypass_reservation_via_a_different_profile_or_label(self):
        self.g.mode = "live"
        original = self.finish("seed", system="first")
        history = [user("seed"), assistant(REPLY)]
        req = request("same question", history=history, system="second")
        req.affinity = digest("client")
        new = self.g.claim(OWNER, req)
        self.assertNotEqual(original.id, new.id)
        self.blocked(request("same question", history=history, system="first"))
        # Identical words in another user's independent scope are unrelated.
        other = request("same question", history=history, metadata={"user_id": "other"})
        separate = self.g.claim(OWNER, other)
        self.assertNotEqual(new.id, separate.id)
        self.g.keep(separate, other, REPLY)
        self.g.keep(new, req, REPLY)
        self.restart()
        self.g.mode = "live"
        self.blocked(request("same question", history=history, system="first"))
        self.blocked(request("same question", history=history, system="third"))
        self.assertEqual(
            self.g.claim(
                OWNER, request("different", history=history, system="first")
            ).id,
            original.id,
        )

    def test_explicit_turn_then_implicit_label_retry_is_not_a_new_turn(self):
        self.g.mode = "live"
        first = request("prior")
        first.affinity = digest("external-label")
        slot = self.g.claim(OWNER, first)
        self.g.keep(slot, first, REPLY)
        self.finish("second", sid=slot.id)
        retry = request("second", history=[user("prior"), assistant(REPLY)])
        retry.affinity = first.affinity
        self.blocked(retry)
        self.restart()
        self.g.mode = "live"
        self.blocked(retry)

    def test_explicit_id_does_not_merge_a_missing_assistant_with_new_input(self):
        slot = self.finish("already answered")
        self.blocked(
            request("new question", history=[user("already answered")]), slot.id
        )
        self.assertEqual(slot.turns, 1)

    def test_digest_only_index_private_mount_and_stable_workspace(self):
        user_text = "prompt-should-not-be-indexed"
        previous = self.finish(
            user_text, system="system-should-not-be-indexed", tools=[TOOL]
        )
        self.assertEqual(stat.S_IMODE(previous.root.stat().st_mode), 0o700)
        for item in self.db.parent.glob("index.sqlite3*"):
            self.assertEqual(stat.S_IMODE(item.stat().st_mode), 0o600)
            raw = item.read_bytes()
            for sensitive in (
                A,
                OWNER,
                user_text,
                "system-should-not-be-indexed",
                TOOL["description"],
                REPLY["content"][0]["text"],
            ):
                self.assertNotIn(sensitive.encode(), raw)
        self.restart()
        self.assertTrue(previous.root.is_dir())
        self.assertFalse(previous.scratch.exists())
        (row,) = self.g.sessions(OWNER)
        self.assertEqual(
            (row["state"], row["last_request_id"]), ("archived", "req_" + "d" * 32)
        )
        self.assertFalse(row["can_resume_probe"])
        self.blocked(request("next"), previous.id)
        restored = self.finish(
            "next", sid=previous.id, system="system-should-not-be-indexed", tools=[TOOL]
        )
        self.assertEqual(
            (restored.root, restored.id, restored.turns),
            (previous.root, previous.id, 2),
        )
        self.assertNotEqual(restored.scratch, previous.scratch)

    def test_duplicate_histories_require_id_no_owner_or_model_fallback(self):
        first = self.finish("same")
        other = self.finish("same", OTHER)
        follow = request("new", history=[user("same"), assistant(REPLY)])
        self.restart()
        self.blocked(follow, other.id)
        self.blocked(request("new", model="opus"), first.id)
        self.blocked(
            request("new", history=[user("wrong"), assistant(REPLY)]), first.id
        )
        self.assertEqual(self.g.claim(OTHER, follow).id, other.id)
        second = self.finish("same")
        self.assertIn("Multiple", self.blocked(follow))
        self.assertEqual(self.g.claim(OWNER, follow, second.id).id, second.id)
        self.blocked(follow, second.id)
        self.assertEqual(self.g.claim(OWNER, follow, first.id).id, first.id)

    def test_concurrent_turn_has_one_writer_and_no_automatic_retry_after_crash(self):
        sid = self.finish("start").id
        self.restart()

        def take(_):
            try:
                return self.g.claim(OWNER, request("next"), sid).id
            except Failure as err:
                return err.code

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(take, range(24)))
        self.assertEqual(outcomes.count(sid), 1)
        self.assertEqual(outcomes.count(409), 23)
        self.restart()
        self.blocked(request("next"), sid)
        (row,) = self.g.sessions(OWNER)
        self.assertEqual(row["reason"], "turn_interrupted")
        self.assertFalse(row["can_resume_probe"])
        self.assertEqual(self.g.overview(OWNER)["history"]["interrupted"], 1)

    def test_idle_expiry_is_not_deletion_and_a_release_cannot_be_resurrected(self):
        first = self.finish("persist")
        stale = copy.copy(first)
        first.deadline = 0
        self.g.service_actions()
        self.assertNotIn(first.id, self.g.saved)
        self.assertTrue(self.g.sessions(OWNER)[0]["can_resume_probe"])
        row = self.finish("again", sid=first.id)
        self.assertEqual(row.turns, 2)
        with self.assertRaises(Failure):
            self.g.archive.write(stale, "running")
        with self.assertRaises(Failure):
            self.g.release(OTHER, row.id)
        self.g.release(OWNER, row.id)
        with self.assertRaises(Failure):
            self.g.archive.write(row, "running")
        self.restart()
        self.assertEqual(self.g.sessions(OWNER), [])
        self.assertFalse(row.root.exists())
        self.blocked(request("oops"), row.id)

    def test_wrong_workspace_is_blocked_and_symlink_target_untouched(self):
        slot = self.finish("start")
        self.restart()
        target = slot.root.with_name("renamed")
        slot.root.rename(target)
        slot.root.symlink_to(target, target_is_directory=True)
        self.blocked(request("next"), slot.id)
        self.assertEqual(self.g.sessions(OWNER)[0]["reason"], "history_unavailable")
        self.g.release(OWNER, slot.id)
        self.assertTrue(target.exists())

    def test_non_private_directory_or_unknown_version_is_refused(self):
        other = self.root / "bad"
        other.mkdir(mode=0o700)
        os.chmod(other, 0o755)
        with self.assertRaises(ValueError):
            Archive(other, "demo")
        self.g.server_close()
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("PRAGMA user_version=17")
        finally:
            conn.close()
        with self.assertRaises(ValueError):
            Archive(self.root, "demo")

    def test_single_writer_is_per_guest_mode(self):
        self.finish("hello")
        with self.assertRaises(BlockingIOError):
            Archive(self.root, "demo")
        for mode in ("live", "deepseek"):
            store = Archive(self.root, mode)
            try:
                self.assertEqual(store.counts(OWNER)["total"], 0)
            finally:
                store.close()
        self.assertEqual(self.g.archive.counts(OWNER)["total"], 1)

    def test_abrupt_exit_keeps_receipts_and_never_reopens_an_unfinished_turn(self):
        # Do not close SQLite or hand the gateway a shutdown callback. Both the
        # archive and the ledger have to recover their own committed WAL records.
        self.g.server_close()
        fixture = """
import os, sys, tempfile
from pathlib import Path
from test_archive import A, OWNER, REPLY, Gateway, request
root = Path(sys.argv[1])
tempfile.tempdir = str(root.parent)
g = Gateway([A], "http://127.0.0.1:1", 0, 60,
            meter_path=root.parent / "usage.db", history_dir=root)
req = request("already finished")
receipt = "req_" + "e" * 32
slot = g.claim(OWNER,req,request_id=receipt)
slot.meter_usage = {"input_tokens":27, "output_tokens":9,
                    "cache_read_input_tokens":25,"cache_creation_input_tokens":3}
g.record(slot,receipt,"ok")
g.keep(slot,req,REPLY)
g.claim(OWNER,request("unfinished"),request_id="req_" + "f" * 32)
os._exit(0)
"""
        subprocess.run(
            [sys.executable, "-B", "-c", fixture, str(self.root)],
            cwd=Path(__file__).parent,
            check=True,
            timeout=10,
        )
        self.g = Gateway(
            [A],
            "http://127.0.0.1:1",
            0,
            60,
            meter_path=self.root.parent / "usage.db",
            history_dir=self.root,
        )
        saved, interrupted = sorted(self.g.sessions(OWNER), key=lambda s: s["state"])
        self.assertEqual(saved["state"], "archived")
        self.assertEqual(interrupted["reason"], "turn_interrupted")
        self.blocked(request("resume"), interrupted["id"])
        self.assertEqual(self.finish("next", sid=saved["id"]).turns, 2)
        totals = self.g.meter.report(OWNER, request_id=saved["last_request_id"])[
            "totals"
        ]
        self.assertEqual((totals["requests"], totals["total_tokens"]), (1, 64))

    def test_no_blank_history_records_are_created_by_repeated_prewarm(self):
        for _ in range(3):
            with patch("runtime.Slot.launch"):
                standby = self.g.prepare_session(
                    OWNER, {"auto_claim": True}, standby=True
                )
                self.g.prepare_session(OWNER, {"name": "待命"})
            self.assertTrue(standby["standby"])
            self.assertEqual(self.g.archive.counts(OWNER)["total"], 0)
            self.restart()
            self.assertFalse(list(self.g.archive.workspaces.glob("*/*")))
            self.assertEqual(self.g.page(OWNER)["total"], 0)

    def test_capacity_and_mixed_pagination_keep_earliest_cold_conversations(self):
        size = MAX_SESSIONS + 19
        self.finish("invisible", OTHER)
        records = [
            self.finish(str(i), name="测试 Straße " + str(i)) for i in range(size)
        ]
        self.assertLessEqual(len(self.g.saved), MAX_SESSIONS)
        self.assertEqual(self.g.page(OWNER, limit=0)["total"], size)
        self.assertEqual(self.g.page(OWNER, search="STRASSE", limit=0)["total"], size)
        self.assertEqual(self.g.page(OWNER, search="测试", limit=0)["total"], size)
        full = sorted(records, key=lambda s: (s.last_use, s.id), reverse=True)
        for start in range(0, size + 9, 7):
            page = self.g.page(OWNER, history=True, offset=start, limit=7)
            self.assertEqual(
                [r["id"] for r in page["data"]], [s.id for s in full[start : start + 7]]
            )
            self.assertEqual(page["has_more"], start + 7 < size)
        self.restart()
        self.assertEqual(len(self.g.overview(OWNER)["sessions"]), 50)
        self.assertEqual(self.g.page(OWNER, offset=2**53)["data"], [])
        self.assertEqual(self.finish("earliest", sid=records[0].id).turns, 2)
        self.assertEqual(len(self.g.saved), 1)

    def test_alma_bash_can_echo_only_the_implicit_foreground_flag(self):
        self.g.mode = "live"
        opts = dict(tools=[ALMA_BASH])
        req = request("read pages", **opts)
        slot = self.g.claim(OWNER, req)
        calls = [
            {
                "type": "tool_use",
                "name": "Bash",
                "id": f"toolu_command_{i}",
                "input": {"command": f"echo {i}", "description": "Show the page"},
            }
            for i in range(3)
        ]
        calls[0]["input"]["run_in_background"] = False
        slot.pending = dict.fromkeys(b["id"] for b in calls)
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.events = Mock()
        self.g.keep(slot, req, {"content": calls})

        echoed = copy.deepcopy(calls)
        for call in echoed:
            call["input"]["run_in_background"] = False
        results = [result(b["id"], "ok")["content"][0] for b in reversed(calls)]
        history = [user("read pages"), assistant({"content": echoed})]
        for changed in (
            {"command": "echo 0"},
            {"description": "Changed"},
            {"timeout_ms": 120000},
            {"run_in_background": True},
            {"run_in_background": 0},
            {"run_in_background": "false"},
            {"extra": False},
        ):
            with self.subTest(changed=changed), patch.dict(echoed[1]["input"], changed):
                self.blocked(request(results, history=history, **opts))
        with patch.dict(echoed[0]["input"]):
            del echoed[0]["input"]["run_in_background"]
            self.blocked(request(results, history=history, **opts))
        self.blocked(request(results[:1], history=history, **opts))
        reply = request(results, history=history, **opts)
        self.assertIs(self.g.claim(OWNER, reply), slot)
        self.assertNotIn("run_in_background", calls[1]["input"])
        slot.pending.clear()
        self.g.keep(slot, reply, REPLY)
        self.blocked(reply)
        follow = [*history, user(results), assistant(REPLY)]
        next_turn = self.g.claim(OWNER, request("again", history=follow, **opts))
        self.assertEqual(next_turn.id, slot.id)

    def test_notification_after_native_bash_keeps_the_rendered_chain(self):
        self.g.mode = "live"

        def prompt(n):
            return (
                "[Context: <reminder>Authoritative Local DateTime: now</reminder> "
                "THREAD ID - Your current thread ID is: qa.]\n\n"
                f"[Message sent-at: now]\n\nquestion {n}"
            )

        def build(text, history=()):
            req = request(text, history=history, tools=[ALMA_BASH])
            req.affinity = digest("external")
            return req

        plain = {"content": [{"type": "text", "text": "done\n"}]}
        notice = {
            "content": [
                {
                    "type": "text",
                    "text": "done\n<alma_notification>OK</alma_notification>",
                }
            ]
        }
        req = build(prompt(1))
        slot = self.g.claim(OWNER, req)
        self.g.keep(slot, req, notice)
        history = [user(prompt(1)), assistant(plain)]
        req = build(prompt(2), history)
        self.assertIs(self.g.claim(OWNER, req), slot)
        call = {
            "type": "tool_use",
            "name": "Bash",
            "id": "toolu_demo",
            "input": {"command": "printf done", "description": "Show the marker"},
        }
        slot.pending = {call["id"]: None}
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.events = Mock()
        self.g.keep(slot, req, {"content": [call]})
        echoed = copy.deepcopy(call)
        echoed["input"]["run_in_background"] = False
        history.extend([user(prompt(2)), assistant({"content": [echoed]})])
        returned = result(call["id"], "done")
        req = build(returned["content"], history)
        self.blocked(build(result("toolu_wrong", "done")["content"], history))
        self.blocked(req, owner=OTHER)
        with patch.dict(echoed["input"], {"command": "different"}):
            self.blocked(build(returned["content"], history))
        self.assertIs(self.g.claim(OWNER, req), slot)
        slot.pending.clear()
        self.g.keep(slot, req, notice)
        self.blocked(req)
        history.extend([returned, assistant(plain)])
        self.restart()
        self.g.mode = "live"
        follow = build(prompt(3), history)
        self.assertEqual(self.g.claim(OWNER, follow).id, slot.id)
        self.assertFalse(follow.import_history)

    def test_foreground_flag_is_not_a_generic_optional_boolean_default(self):
        from gateway import tool_echo

        args = {"command": "echo 1", "description": "test", "run_in_background": False}
        schema = ALMA_BASH["input_schema"]
        required = [*schema["required"], "run_in_background"]
        props = schema["properties"]
        flag = {"type": "boolean", "default": True}
        for name, contract in (
            ("Other", schema),
            ("Bash", {**schema, "required": required}),
            ("Bash", {**schema, "additionalProperties": True}),
            ("Bash", {**schema, "properties": {"run_in_background": flag}}),
            ("Bash", {**schema, "properties": {**props, "run_in_background": flag}}),
        ):
            tools = {name: {"inputSchema": contract}}
            call = {"type": "tool_use", "name": name, "id": "toolu_x", "input": args}
            self.assertIsNone(tool_echo([assistant({"content": [call]})], tools))

    def test_alma_parallel_file_tools_echo_only_their_own_defaults(self):
        self.g.mode = "live"

        def tool(name, required, **properties):
            return {
                "name": name,
                "input_schema": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                },
            }

        tools = [
            tool(
                "Glob",
                ["pattern"],
                pattern={"type": "string", "minLength": 1},
                path={"type": "string", "default": "."},
                limit={
                    "type": "integer",
                    "default": 200,
                    "exclusiveMinimum": 0,
                    "maximum": 2000,
                },
                includeStats={"type": "boolean"},
            ),
            tool(
                "Write",
                ["file_path", "content"],
                file_path={"type": "string"},
                content={"type": "string"},
                create_directories={"type": "boolean"},
            ),
            tool(
                "Edit",
                ["file_path", "old_string"],
                file_path={"type": "string"},
                old_string={"type": "string", "minLength": 1},
                new_string={"type": "string", "default": ""},
                replace_all={"type": "boolean"},
            ),
        ]
        req = request("parallel file tools", tools=tools)
        slot = self.g.claim(OWNER, req)
        examples = [
            ({"pattern": "*.txt"}, "includeStats", True),
            ({"file_path": "a.txt", "content": "draft"}, "create_directories", True),
            (
                {"file_path": "b.txt", "old_string": "x", "new_string": "y"},
                "replace_all",
                False,
            ),
        ]
        calls = []
        for spec, (args, flag, value) in zip(tools, examples):
            # Two calls per tool distinguish an added flag from a dropped one.
            for values in (args, {**args, flag: value}):
                calls.append(
                    {
                        "type": "tool_use",
                        "name": spec["name"],
                        "id": f"toolu_files_{len(calls)}",
                        "input": values,
                    }
                )
        slot.pending = dict.fromkeys(b["id"] for b in calls)
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.events = Mock()
        self.g.keep(slot, req, {"content": calls})
        echoed = copy.deepcopy(calls)
        for call in echoed[:2]:
            call["input"].update(path=".", limit=200)
        for call, (_, flag, value) in zip(echoed[::2], examples):
            call["input"][flag] = value
        results = [result(b["id"], "ok")["content"][0] for b in reversed(calls)]
        history = [user("parallel file tools"), assistant({"content": echoed})]

        def reply():
            return request(results, history=history, tools=tools)

        for i, (_, flag, value) in enumerate(examples):
            added, explicit = echoed[2 * i : 2 * i + 2]
            with self.subTest(tool=added["name"]):
                for invalid in (not value, int(value)):
                    with patch.dict(added["input"], {flag: invalid}):
                        self.blocked(reply())
                with patch.dict(explicit["input"]):
                    del explicit["input"][flag]
                    self.blocked(reply())
                with patch.dict(added, name=tools[i - 1]["name"]):
                    self.blocked(reply())
                with patch.dict(added["input"], {examples[i - 1][1]: value}):
                    self.blocked(reply())
                field = tools[i]["input_schema"]["required"][-1]
                with patch.dict(added["input"], {field: "changed"}):
                    self.blocked(reply())
        returned = reply()
        self.assertIs(self.g.claim(OWNER, returned), slot)
        slot.pending.clear()
        self.g.keep(slot, returned, REPLY)
        self.blocked(returned)
        follow = [*history, user(results), assistant(REPLY)]
        next_turn = self.g.claim(OWNER, request("next", history=follow, tools=tools))
        self.assertEqual(next_turn.id, slot.id)

    def pending_defaults(self, label):
        self.g.mode = "live"
        schema = {
            "type": "object",
            "properties": {
                "id": {"type": "string", "default": "first"},
                "offset": {"type": "integer", "default": 1},
                "limit": {"type": "integer", "default": 10},
                "options": {"type": "object", "default": {"safe": True}},
            },
            "required": ["id"],
        }
        opts = dict(tools=[{**TOOL, "input_schema": schema}], metadata={"user_id": "u"})
        req = request("batch", **opts)
        req.affinity = digest(label)
        slot = self.g.claim(OWNER, req)
        args = [{"id": "first", "offset": 1, "limit": 2}, {"id": "second"}]
        calls = [
            {
                "type": "tool_use",
                "name": TOOL["name"],
                "id": f"toolu_{label}_{i}",
                "input": values,
            }
            for i, values in enumerate(args)
        ]
        thought = {"type": "thinking", "thinking": "", "signature": "original"}
        slot.pending = dict.fromkeys(b["id"] for b in calls)
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.events = Mock()
        self.g.keep(slot, req, {"content": [thought, *calls]})
        echo = copy.deepcopy(calls)
        echo[0]["input"]["options"] = {"safe": True}
        echo[1]["input"].update(offset=1, limit=10)
        results = [result(b["id"], "ok")["content"][0] for b in reversed(calls)]
        history = [user("batch"), assistant({"content": [thought, *echo]})]
        return slot, request(results, history=history, **opts)

    def test_tool_echo_is_bound_to_the_waiting_process_and_exact_call_set(self):
        slot, reply = self.pending_defaults("a")
        other, late = self.pending_defaults("b")
        original = slot.prefix
        self.blocked(reply, owner=OTHER)
        self.blocked(reply, other.id)
        for attr, value in (
            ("affinity", other.affinity),
            ("scope_digest", digest("different scope")),
            ("profile", digest("different tools")),
            ("path", "/v1/chat/completions"),
            ("tokens", 1024),
            ("results", dict(list(reply.results.items())[:1])),
            ("results", dict.fromkeys(other.pending)),
        ):
            with self.subTest(attr=attr), patch.object(reply, attr, value):
                self.blocked(reply)
                self.blocked(reply, slot.id)
        self.assertEqual((slot.phase, other.phase), ("waiting_tool", "waiting_tool"))
        self.assertIs(self.g.claim(OWNER, reply), slot)
        self.assertEqual((slot.phase, other.phase), ("delivering", "waiting_tool"))
        self.assertEqual(slot.prefix, original)
        slot.pending.clear()
        self.g.keep(slot, reply, REPLY)
        self.blocked(reply)
        self.blocked(reply, slot.id)
        other.terminal.process.poll.return_value = 1
        self.blocked(late)
        self.assertNotIn(other.id, self.g.saved)
        self.blocked(late, other.id)

    def test_tool_echo_only_adds_optional_defaults_per_call(self):
        slot, reply = self.pending_defaults("a")
        thought, first, second = reply.messages[-2]["content"]
        # The other call adds offset=1. It cannot replace the explicit
        # offset=1 on the first call, even when the global key set grows.
        for field in ("offset", "limit", "id"):
            with self.subTest(removed=field), patch.dict(first["input"]):
                del first["input"][field]
                self.blocked(reply)
        for obj, change in (
            (first["input"], {"limit": 10}),
            (first["input"], {"options": {"safe": 1}}),
            (second, {"id": "toolu_other"}),
            (second, {"name": "another_tool"}),
            (thought, {"signature": "replaced"}),
        ):
            with self.subTest(change=change), patch.dict(obj, change):
                self.blocked(reply)
        # A client may omit the entire thinking block, as in ordinary turns.
        reply.messages[-2]["content"].pop(0)
        self.assertIs(self.g.claim(OWNER, reply, slot.id), slot)
        self.assertEqual(slot.phase, "delivering")

    def pending_mixed_signatures(self, *, add_default=False):
        self.g.mode = "live"
        tool = copy.deepcopy(TOOL)
        tool["input_schema"]["properties"].update(
            offset={"type": "integer", "default": 1},
            limit={"type": "integer", "default": 10},
        )
        opts = dict(tools=[tool], thinking={"type": "adaptive"})
        first = request("remember", **opts)
        slot = self.g.claim(OWNER, first)
        thought = {"type": "thinking", "thinking": "", "signature": "S1"}
        self.g.keep(slot, first, {"content": [thought, *REPLY["content"]]})

        # The client drops S1 before the next turn but echoes S2 verbatim.
        visible = [user("remember"), assistant(REPLY)]
        second = request("lookup", history=visible, **opts)
        self.assertIs(self.g.claim(OWNER, second), slot)
        call = {
            "type": "tool_use",
            "id": "toolu_mixed",
            "name": tool["name"],
            "input": {"id": "42", "offset": 1},
        }
        msg = {"content": [{**thought, "signature": "S2"}, call]}
        slot.pending = {call["id"]: None}
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.events = Mock()
        self.g.keep(slot, second, msg)
        echoed = copy.deepcopy(msg)
        if add_default:
            echoed["content"][1]["input"]["limit"] = 10
        history = [*visible, user("lookup"), assistant(echoed)]
        answer = result(call["id"], "ok")["content"]
        return slot, request(answer, history=history, **opts)

    def test_tool_result_keeps_new_signature_after_omitting_prior_thinking(self):
        slot, reply = self.pending_mixed_signatures()
        with patch.dict(reply.messages[-2]["content"][0], signature="changed"):
            self.blocked(reply)
            self.blocked(reply, slot.id)
        with patch.dict(reply.messages[0]["content"][0], text="other history"):
            self.blocked(reply)
        self.assertIs(self.g.claim(OWNER, reply), slot)

    def test_tool_defaults_keep_new_signature_after_omitting_prior_thinking(self):
        slot, reply = self.pending_mixed_signatures(add_default=True)
        thought, call = reply.messages[-2]["content"]
        with patch.dict(thought, signature="changed"):
            self.blocked(reply)
        with patch.dict(call["input"]):
            del call["input"]["offset"]
            self.blocked(reply)
        self.assertIs(self.g.claim(OWNER, reply), slot)

    def test_partially_delivered_tool_results_are_not_resumed(self):
        req = request("two calls", tools=[TOOL])
        slot = self.g.claim(OWNER, req)
        slot.pending = {"toolu_1": object(), "toolu_2": object()}
        calls = [
            {
                "type": "tool_use",
                "name": TOOL["name"],
                "id": i,
                "input": {"id": "sensitive-order"},
            }
            for i in slot.pending
        ]
        self.g.keep(slot, req, {"content": calls})
        self.assertEqual(slot.phase, "waiting_tool")
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.events = Mock()
        other = request("unused", tools=[TOOL], messages=[result("toolu_1", "one")])
        self.blocked(other, slot.id)
        answer = user(
            [result(x, "external-result")["content"][0] for x in slot.pending]
        )
        reply = request("unused", tools=[TOOL], messages=[answer])
        # This regression exercises a crash after one of two replies was sent.
        self.assertIs(self.g.claim(OWNER, reply, slot.id), slot)
        self.assertEqual(slot.phase, "delivering")
        slot.pending.pop("toolu_1")
        self.restart()
        self.assertIn("Do not replay", self.blocked(reply, slot.id))
        self.assertEqual(self.g.sessions(OWNER)[0]["reason"], "tool_interrupted")
        for item in self.db.parent.glob("index.sqlite3*"):
            data = item.read_bytes()
            self.assertNotIn(b"sensitive-order", data)
            self.assertNotIn(b"external-result", data)

    def test_index_error_before_a_turn_does_not_mutate_ready_history(self):
        first = self.finish("hello")
        self.g.archive.conn.execute("PRAGMA query_only=ON")
        self.blocked(request("fail"), first.id, code=503)
        self.assertFalse(self.g.running)
        self.g.archive.conn.execute("PRAGMA query_only=OFF")
        self.assertEqual(self.g.overview(OWNER)["history"]["errors"], 1)
        self.assertEqual(self.finish("again", sid=first.id).turns, 2)

    def test_invalid_stored_selector_fails_closed(self):
        previous = self.finish("secret")
        self.restart()
        self.g.archive.conn.execute("UPDATE conversations SET model='--invalid'")
        self.blocked(request("never delivered"), previous.id, code=503)
        with self.assertRaises(Failure):
            self.g.sessions(OWNER)
