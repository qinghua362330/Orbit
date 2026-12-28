"""Real, unmodified CLI and Rust PTY; all model requests terminate on loopback."""

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from email.message import Message
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import admission
import mock_model
import resident
import runtime
from demo_files import pdf
from gateway import Gateway, Handler, selectors, start_gateway
from runtime import Failure
from schema import Request, digest
from test_admission import wire
from test_gateway import ALMA_BASH, TOOL, A, assistant, result, text_of, user
from test_media import IMAGE, block
from test_preclaim import channel, packet, receive


SEARCH = {
    "name": "ToolSearch",
    "input_schema": {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    },
}
DISCOVERED = {**TOOL, "name": "mcp__client__lookup", "defer_loading": True}


def reference(name):
    return {"type": "tool_reference", "tool_name": name}


class OfflineHistoryCase(unittest.TestCase):
    """Exercise real history reservations without opening sockets or starting a CLI."""

    def setUp(self):
        self.enterContext(
            patch.object(ThreadingHTTPServer, "__init__", return_value=None)
        )
        self.enterContext(patch.object(ThreadingHTTPServer, "server_close"))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "history"
        self.owner = digest(A)
        self.g = None
        self.restart()
        self.addCleanup(lambda: self.g.server_close())

    def restart(self):
        if self.g:
            self.g.server_close()
        self.g = Gateway([A], "http://127.0.0.1:1", 0, 60, history_dir=self.root)
        self.g.mode = self.g.archive.mode = "live"

    @staticmethod
    def reply(n, signed=True):
        content = [{"type": "text", "text": f"answer {n}"}]
        if signed:
            content.insert(
                0, {"type": "thinking", "thinking": "", "signature": f"sig-{n}"}
            )
        return {"content": content}

    @staticmethod
    def messages_request(messages, **options):
        req = Request(
            {
                "model": "opus",
                "thinking": {"type": "adaptive"},
                "tools": [TOOL],
                "messages": messages,
                **options,
            },
            native_cache=True,
        )
        req.path = "/v1/messages"
        req.chat = False
        req.previous_id = req.response_id = None
        return req


class HistoryImportTests(OfflineHistoryCase):
    @staticmethod
    def call(key):
        return {
            "type": "tool_use",
            "name": TOOL["name"],
            "id": key,
            "input": {"id": "42"},
        }

    def test_repair_is_confined_to_new_history_not_delivery_or_retries(self):
        past = [
            user("previous question"),
            assistant({"content": [self.call("one"), self.call("two")]}),
            result("one", "first receipt"),
            result("one", "duplicate"),
            result("unknown", "<system-reminder>orphan</system-reminder>"),
            {"role": "assistant", "content": "finished"},
            user("new question"),
        ]
        for route in ("/v1/messages", "/v1/chat/completions", "/v1/responses"):
            with self.subTest(route=route):
                req = self.messages_request(past)
                req.path = route
                original = digest(req.messages)
                slot = self.g.claim(self.owner, req)
                self.assertTrue(req.import_history)
                self.assertFalse(req.live_results)
                self.assertEqual(req.prompt, "new question")
                self.assertEqual(digest(req.messages), original)
                paired, missing, duplicate, orphan = req.import_seed[2]["content"]
                self.assertEqual(paired["content"], "first receipt")
                self.assertEqual(missing["tool_use_id"], "two")
                self.assertTrue(missing["is_error"])
                for block, label in ((duplicate, "duplicate"), (orphan, "orphan")):
                    self.assertEqual(block["type"], "text")
                    self.assertIn(label, block["text"])
                    self.assertNotIn("<system-reminder>", block["text"])
                self.g.keep(slot, req, self.reply(1, signed=False))
                retry = self.messages_request(past)
                retry.path = route
                with self.assertRaisesRegex(Failure, "already submitted"):
                    self.g.claim(self.owner, retry)
                more = self.messages_request(
                    [*past, assistant(self.reply(1, signed=False)), user("again")]
                )
                more.path = route
                self.assertIs(self.g.claim(self.owner, more), slot)
                self.assertFalse(more.import_history)
                self.g.keep(slot, more, self.reply(2, signed=False))

    def test_unmatched_results_and_pending_process_are_never_imported(self):
        first = self.messages_request([user("pending")])
        slot = self.g.claim(self.owner, first)
        slot.pending = {"one": None, "two": None}
        slot.terminal = Mock()
        slot.events = Mock()
        slot.terminal.process.poll.return_value = None
        reply = {"content": [self.call("one"), self.call("two")]}
        self.g.keep(slot, first, reply)
        history = [user("pending"), assistant(reply)]
        for tail, opts in (
            ([user("new question")], {}),
            ([user("new question")], {"model": "sonnet"}),
            ([result("one", "partial")], {}),
            ([result("one", "partial"), result("other", "foreign")], {}),
            ([result("one", "partial"), user("and question")], {"model": "sonnet"}),
        ):
            req = self.messages_request([*history, *tail], **opts)
            with self.assertRaises(Failure) as error:
                self.g.claim(self.owner, req)
            self.assertEqual(error.exception.code, 409)
            self.assertIsNone(req.import_seed)
            self.assertEqual(slot.phase, "waiting_tool")
        missing = self.messages_request(
            [user("unknown"), assistant(reply), user("new")]
        )
        missing.previous_id = "resp_unknown"
        with self.assertRaises(ValueError):
            self.g.claim(self.owner, missing)
        req = self.messages_request(
            [*history, result("two", "two"), result("one", "one")]
        )
        self.assertIs(self.g.claim(self.owner, req), slot)
        self.assertFalse(req.import_history)
        self.assertEqual(req.live_results.keys(), slot.pending.keys())


class SearchHandoffTests(OfflineHistoryCase):
    def waiting(self, *, name="ToolSearch", extra=()):
        self.tools = [SEARCH, TOOL, *extra]
        first = self.messages_request([user("discover")], tools=self.tools)
        slot = self.g.claim(self.owner, first)
        slot.pending = {"toolu_search": None}
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.events = Mock()
        answer = self.reply(1)
        answer["content"].append(
            {
                "type": "tool_use",
                "name": name,
                "id": "toolu_search",
                "input": {"query": "select:" + DISCOVERED["name"]},
            }
        )
        self.history = [user("discover"), assistant(answer)]
        self.g.keep(slot, first, answer)
        self.slot = slot
        self.data = result("toolu_search", [reference(DISCOVERED["name"])])

    def continuation(self, **options):
        options.setdefault("tools", [*self.tools, DISCOVERED])
        return self.messages_request([*self.history, self.data], **options)

    def rejected(self, req, sid=None, *, owner=None):
        version = self.slot.version
        with self.assertRaises(Failure) as failure:
            self.g.claim(owner or self.owner, req, sid)
        self.assertEqual(failure.exception.code, 409)
        self.assertEqual(self.slot.version, version)
        self.assertEqual(self.slot.phase, "waiting_tool")
        self.assertIn("toolu_search", self.slot.pending)

    def test_only_exact_live_search_can_expand_a_catalog(self):
        self.waiting()
        slot = self.slot
        prior = slot.profile
        self.rejected(self.continuation(), owner=digest("other user"))
        self.rejected(self.continuation(), slot.id, owner=digest("other user"))
        self.rejected(self.continuation(model="sonnet"))
        self.rejected(self.continuation(system="changed"))
        self.rejected(self.continuation(output_config={"effort": "low"}))
        self.rejected(self.continuation(max_tokens=2048))
        other_thread = self.continuation()
        other_thread.affinity = "other"
        self.rejected(other_thread)
        other_route = self.continuation()
        other_route.path = "/v1/responses"
        self.rejected(other_route)
        for tools in (
            [SEARCH, DISCOVERED],
            [SEARCH, {**TOOL, "description": "changed"}, DISCOVERED],
            [SEARCH, {**TOOL, "strict": True}, DISCOVERED],
            [*self.tools, {**DISCOVERED, "defer_loading": False}],
            [*self.tools, DISCOVERED, {**DISCOVERED, "name": "another"}],
        ):
            with self.subTest(names=[t["name"] for t in tools]):
                self.rejected(self.continuation(tools=tools))
        thought, call = self.history[1]["content"][::2]
        for obj, change in (
            (thought, {"signature": "modified"}),
            (thought, {"thinking": "modified"}),
            (call, {"input": {"query": "other"}}),
        ):
            with patch.dict(obj, change):
                self.rejected(self.continuation())
                self.rejected(self.continuation(), slot.id)
        self.assertEqual(slot.profile, prior)
        # A client need not send an empty thinking delta alongside a signature.
        del thought["thinking"]
        reply = self.continuation(stream=True)
        self.assertIs(self.g.claim(self.owner, reply), slot)
        self.assertTrue(reply.refresh_tools)
        self.assertNotEqual(slot.profile, prior)
        self.assertEqual(slot.phase, "delivering")
        self.assertNotIn("defer_loading", slot.turn_extra(reply))
        self.assertEqual(slot.loaded_tools, {DISCOVERED["name"]})
        self.assertTrue(reply.definitions[DISCOVERED["name"]]["defer_loading"])
        slot.pending.clear()
        self.g.keep(slot, reply, self.reply(2))
        for sid in (None, slot.id):
            with self.assertRaises(Failure) as consumed:
                self.g.claim(self.owner, self.continuation(), sid)
            self.assertEqual(consumed.exception.code, 409)
        history = [*self.history, self.data, assistant(self.reply(2)), user("next")]
        again = self.messages_request(history, tools=[*self.tools, DISCOVERED])
        restored = self.g.claim(self.owner, again)
        self.assertEqual(restored.id, slot.id)
        self.assertFalse(again.refresh_tools)
        self.g.keep(restored, again, self.reply(3))
        self.restart()
        by_id = self.messages_request([user("again")], tools=[DISCOVERED, *self.tools])
        cold = self.g.claim(self.owner, by_id, slot.id)
        self.assertEqual(cold.loaded_tools, {DISCOVERED["name"]})
        self.assertNotIn("defer_loading", cold.turn_extra(by_id))
        self.g.keep(cold, by_id, self.reply(4))

    def test_declared_default_and_new_definition_can_arrive_together(self):
        props = SEARCH["input_schema"]["properties"]
        with patch.dict(props, max_results={"type": "integer", "default": 5}):
            self.waiting()
            args = self.history[-1]["content"][-1]["input"]
            args["max_results"] = 6
            self.rejected(self.continuation())
            args["max_results"] = 5
            req = self.continuation()
            self.assertIs(self.g.claim(self.owner, req), self.slot)
            self.assertTrue(req.echo_prefix)
            self.slot.pending.clear()
            self.g.keep(self.slot, req, self.reply(2))
            follow = self.messages_request(
                [*self.history, self.data, assistant(self.reply(2)), user("again")],
                tools=[*self.tools, DISCOVERED],
            )
            self.assertEqual(self.g.claim(self.owner, follow).id, self.slot.id)

    def test_reference_with_text_must_still_match_a_pending_search(self):
        self.waiting(name=TOOL["name"], extra=[DISCOVERED])
        for name in (DISCOVERED["name"], "not_listed"):
            content = [reference(name), {"type": "text", "text": "answer"}]
            data = result("toolu_search", content)
            with self.assertRaisesRegex(ValueError, "ToolSearch"):
                self.messages_request([*self.history, data], tools=self.tools)
            req = self.messages_request([data], tools=self.tools)
            self.rejected(req, self.slot.id)

    def test_only_declared_names_are_exposed_on_an_explicit_continuation(self):
        self.waiting(extra=[{**DISCOVERED, "name": "unrelated"}])
        tools = [*self.tools, DISCOVERED]
        content = self.data["content"][0]
        with patch.dict(content, is_error=True), self.assertRaises(ValueError):
            self.continuation()
        for name in ("unknown", "a.*", "", 17):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.messages_request(
                    [result("toolu_search", [reference(name)])], tools=tools
                )
        content["content"].extend([reference("unknown"), reference(DISCOVERED["name"])])
        req = self.messages_request([self.data], tools=tools)
        self.assertIs(self.g.claim(self.owner, req, self.slot.id), self.slot)
        self.assertEqual(req.references, {"toolu_search": {DISCOVERED["name"]}})
        self.assertEqual(
            req.results["toolu_search"]["content"],
            [
                {"type": "text", "text": "mcp__slot__" + DISCOVERED["name"]},
                {"type": "text", "text": "[tool_reference: unknown]"},
            ],
        )
        for turn in (req, self.messages_request([user("again")], tools=tools)):
            api = json.loads(self.slot.turn_extra(turn))
            flags = {t["name"]: t.get("defer_loading") for t in api["tools"]}
            self.assertTrue(flags["mcp__slot__unrelated"])
            self.assertIsNone(flags["mcp__slot__" + DISCOVERED["name"]])
        self.slot.pending.clear()
        self.g.keep(self.slot, req, self.reply(2))

    def test_bad_search_id_expiry_and_interrupted_cli_cannot_be_replayed(self):
        self.waiting()
        with patch.dict(self.data["content"][0], tool_use_id="different"):
            req = self.messages_request([self.data], tools=[*self.tools, DISCOVERED])
            self.rejected(req, self.slot.id)
        self.slot.deadline = 0
        with self.assertRaises(Failure) as expired:
            self.g.claim(self.owner, self.continuation())
        self.assertIn(expired.exception.code, (409, 410))
        self.assertNotIn(self.slot.id, self.g.saved)
        self.restart()
        with self.assertRaises(Failure):
            self.g.claim(self.owner, self.continuation(), self.slot.id)


class PoolAdmissionTests(OfflineHistoryCase):
    def test_no_durable_intent_or_interruption_when_previous_pid_cannot_drain(self):
        req = self.messages_request([user("first")])
        slot = self.g.claim(self.owner, req)
        self.g.keep(slot, req, self.reply(1))
        sid = slot.id
        self.restart()
        self.g.pool = resident.ResidentPool()
        before = dict(self.g.archive.lookup(self.owner, sid))
        req = self.messages_request([user("next")])
        with (
            patch.object(self.g.pool, "has_room", return_value=False),
            patch.object(resident, "DRAIN_TIMEOUT", 0),
            self.assertRaises(Failure) as blocked,
        ):
            self.g.claim(self.owner, req, sid)
        self.assertEqual(blocked.exception.code, 503)
        self.assertEqual(dict(self.g.archive.lookup(self.owner, sid)), before)
        self.assertFalse(self.g.running)
        original = self.g.claim(self.owner, req, sid)
        self.assertEqual(original.id, sid)
        self.g.keep(original, req, self.reply(2))
        self.assertEqual(self.g.archive.lookup(self.owner, sid)["turns"], 2)

    def test_delayed_standby_cannot_cross_account_change(self):
        self.g.pool = resident.ResidentPool()
        epoch = self.g.login_epoch
        self.g._refresh_signed_in_standby()
        self.assertIsNone(
            self.g.prepare_session(
                self.owner, {"auto_claim": True}, standby=True, standby_epoch=epoch
            )
        )
        self.assertFalse(self.g.running or self.g.saved)


class ManagedPolicyTests(OfflineHistoryCase):
    def setUp(self):
        super().setUp()
        self.g.passive_quota = self.g.quota
        self.g.resident = self.owner
        self.g.pool = resident.ResidentPool()
        self.g.pool.resources = 12
        self.g.pool.check_memory(8000)
        self.g.refresh_after = float("inf")
        self.g.quota.project(
            self.g.login.plan_epoch,
            (1, None, None),
            {
                "status": "ok",
                "subscription_type": "max",
                "rate_limit_tier": "default_claude_max_20x",
            },
        )
        self.policy = admission.parse([wire()])

    def request(self, n):
        req = self.messages_request([user(f"synthetic {n}")])
        req.admission = self.policy
        return req

    def test_concurrent_claims_honor_verified_class_and_live_downshift(self):
        def attempt(i):
            try:
                return self.g.claim(self.owner, self.request(i))
            except Failure as exc:
                self.assertEqual(exc.code, 429)
                return None

        with ThreadPoolExecutor(max_workers=15) as executor:
            accepted = list(executor.map(attempt, range(15)))
        self.assertEqual(sum(s is not None for s in accepted), 12)
        self.assertEqual(len(self.g.running), 12)
        self.assertEqual(len(self.g.pool.members), 12)
        self.assertEqual(self.g.pool.blanks, 4)
        self.g.pool.check_memory(100)
        self.assertIsNone(attempt("low pressure"))
        self.assertEqual(len(self.g.running), 12)
        for s in tuple(self.g.running):
            self.g.drop(s)
        self.g.pool.check_memory(8000)
        self.g.quota.clear()
        self.assertEqual(sum(attempt(i + 20) is not None for i in range(6)), 4)

    def test_missing_policy_or_unmanaged_guest_cannot_enable_extra_turns(self):
        for managed in (True, False):
            if not managed:
                self.g.passive_quota = None
            for i in range(5):
                req = self.request(f"{managed} {i}")
                if managed:
                    req.admission = None
                if i < 4:
                    self.g.claim(self.owner, req)
                    self.assertFalse(hasattr(req, "turn_limit"))
                else:
                    with self.assertRaises(Failure) as blocked:
                        self.g.claim(self.owner, req)
                    self.assertEqual(blocked.exception.code, 429)
            for s in tuple(self.g.running):
                self.g.drop(s)

    def test_no_charge_on_drain_or_standby_and_admission_counter_is_guest_local(self):
        self.policy["tiers"]["max_20x"]["hourly"] = 1
        with (
            patch.object(self.g.pool, "has_room", return_value=False),
            patch.object(resident, "DRAIN_TIMEOUT", 0),
            self.assertRaises(Failure) as unavailable,
        ):
            self.g.claim(self.owner, self.request("draining"))
        self.assertEqual(unavailable.exception.code, 503)
        blank = self.g.claim(
            self.owner, self.request("warm"), preparing=True, standby=True
        )
        self.assertFalse(hasattr(self.g, "_admission_rpm"))
        self.g.drop(blank)
        self.g.claim(self.owner, self.request("first admission"))
        with self.assertRaisesRegex(Failure, "Hourly") as blocked:
            self.g.claim(self.owner, self.request("second admission"))
        self.assertEqual(blocked.exception.code, 429)
        self.assertEqual(len(self.g._admission_rpm), 1)
        self.assertEqual(len(self.g.running), 1)

    def test_authorized_usage_limit_cannot_be_bypassed_by_lock_contention(self):
        self.g.quota.refresh(
            lambda: {
                "status": "ok",
                "five_hour": {"used_percentage": 100, "resets_at": None},
            }
        )
        with self.assertRaisesRegex(Failure, "usage limit") as blocked:
            self.g.claim(self.owner, self.request("usage stop"))
        self.assertEqual(blocked.exception.code, 429)
        with self.g.quota._lock, self.assertRaisesRegex(Failure, "being updated"):
            self.g.claim(self.owner, self.request("cache busy"))
        self.assertFalse(self.g.running)
        self.assertFalse(hasattr(self.g, "_admission_rpm"))

    def test_legacy_caller_respects_lower_machine_ceiling(self):
        self.g.pool.check_memory(100)
        first, second = self.request("first"), self.request("second")
        first.admission = second.admission = None
        self.g.claim(self.owner, first)
        with self.assertRaises(Failure) as pressure:
            self.g.claim(self.owner, second)
        self.assertEqual(pressure.exception.code, 429)
        self.assertEqual(len(self.g.running), 1)

    def test_live_delivery_survives_shrink_and_cant_be_replayed(self):
        first = self.request("pending")
        waiting = self.g.claim(self.owner, first)
        key = "toolu_" + "a" * 32
        waiting.pending = {key: None}
        waiting.terminal = Mock()
        waiting.terminal.process.poll.return_value = None
        waiting.events = Mock()
        reply = {"content": [HistoryImportTests.call(key)]}
        self.g.keep(waiting, first, reply)
        for n in range(5):
            self.g.claim(self.owner, self.request(n))
        self.g.pool.check_memory(100)
        self.policy["tiers"]["max_20x"]["rpm"] = 1
        with self.assertRaises(Failure) as blocked:
            self.g.claim(self.owner, self.request("new"))
        self.assertEqual(blocked.exception.code, 429)
        followup = self.messages_request(
            [*first.messages, assistant(reply), result(key, "reply")]
        )
        followup.admission = self.policy
        with self.g.quota._lock:
            self.assertIs(self.g.claim(self.owner, followup), waiting)
        self.assertEqual(followup.turn_limit, 1)
        self.assertEqual(len(self.g.running), 6)
        with self.assertRaises(Failure) as duplicate:
            self.g.claim(self.owner, followup)
        self.assertEqual(duplicate.exception.code, 409)

    def test_authenticated_wire_enforces_policy_and_reports_only_successful_turns(self):
        fields = f"X-Orbit-Admission: {wire()}\r\n"
        stub = {
            "content": [{"type": "text", "text": "OK"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {},
        }
        with (
            patch.object(runtime.Slot, "launch"),
            patch.object(runtime.Slot, "turn", return_value=stub) as turn,
            channel(self.g) as sock,
        ):
            for stream in (False, True):
                body = json.dumps(
                    {
                        "model": "opus",
                        "messages": [user(f"wire {stream}")],
                        "stream": stream,
                    }
                ).encode()
                sock.sendall(packet(key=A, fields=fields, body=body))
                status, headers, response = receive(sock)
                self.assertEqual(status, 200, response)
                self.assertEqual(headers.get_all("X-Orbit-Turn-Limit"), ["12"])
                self.assertNotIn("X-Orbit-Admission", headers)
                self.assertNotIn(b"max_20x", response)
                req = turn.call_args.args[0]
                self.assertEqual(req.admission, self.policy)
                self.assertNotIn("max_20x", req.extra)
            sock.sendall(packet(key=A))
            status, headers, _ = receive(sock)
            self.assertEqual(status, 200)
            self.assertNotIn("X-Orbit-Turn-Limit", headers)
            self.assertIsNone(turn.call_args.args[0].admission)
            sock.sendall(packet(key=A, fields=fields + fields))
            status, headers, response = receive(sock)
            self.assertEqual(status, 400, response)
            self.assertNotIn("X-Orbit-Turn-Limit", headers)
            self.assertIn(b"Invalid admission policy", response)
            self.assertNotIn(b"max_20x", response)
            self.assertEqual(turn.call_count, 3)
        self.assertNotIn("max_20x", json.dumps(self.g.overview(self.owner)))


class ThoughtHistoryTests(OfflineHistoryCase):
    def setUp(self):
        super().setUp()
        self.slot = self.complete(1)
        self.assertIs(self.complete(2), self.slot)

    def request(self, n, echo="latest", *, thread="one", **options):
        history = []
        for i in range(1, n):
            signed = echo == "all" or (echo == "latest" and i == n - 1)
            history.extend([user(f"question {i}"), assistant(self.reply(i, signed))])
        req = self.messages_request([*history, user(f"question {n}")], **options)
        req.affinity = digest(thread) if thread else None
        return req

    def complete(self, n, echo="latest", *, sid=None):
        req = self.request(n, echo, thread=None if sid else "one")
        slot = self.g.claim(self.owner, req, sid)
        self.assertFalse(req.import_history)
        self.g.keep(slot, req, self.reply(n))
        return slot

    def test_latest_signature_rolls_forward_without_losing_other_echoes(self):
        for n, echo in enumerate(("latest", "latest", "all", "none", "latest"), 3):
            self.assertIs(self.complete(n, echo), self.slot)

    def test_explicit_session_accepts_the_original_latest_signature(self):
        self.assertIs(self.complete(3, sid=self.slot.id), self.slot)

    def test_mixed_echo_does_not_bypass_identity_or_transcript_checks(self):
        signature = self.request(3)
        signature.messages[-2]["content"][0]["signature"] = "changed"
        thought = self.request(3)
        thought.messages[-2]["content"][0]["thinking"] = "changed"
        history = self.request(3)
        history.messages[0]["content"][0]["text"] = "changed"
        for label, req in (
            ("signature", signature),
            ("thought", thought),
            ("history", history),
            ("tools", self.request(3, tools=[])),
            ("scope", self.request(3, metadata={"user_id": "other"})),
            ("thread", self.request(3, thread="two")),
        ):
            with self.subTest(label=label):
                if label != "thread":  # A session ID and thread label are exclusive.
                    with (
                        patch.object(req, "affinity", None),
                        self.assertRaises(Failure) as error,
                    ):
                        self.g.claim(self.owner, req, self.slot.id)
                    self.assertEqual(error.exception.code, 409)
                # Stateless clients may import a changed transcript in isolation.
                req.messages[-1]["content"][0]["text"] = f"probe {label}"
                try:
                    other = self.g.claim(self.owner, req)
                except Failure as exc:
                    self.assertEqual(exc.code, 409)
                else:
                    self.assertTrue(req.import_history)
                    self.assertNotEqual(other.id, self.slot.id)
                    self.g.keep(other, req, self.reply(3))
                self.assertEqual(self.slot.turns, 2)
                self.assertEqual(self.slot.phase, "ready")

    def test_mixed_echo_reserves_the_same_input_across_retries(self):
        self.assertIs(self.complete(3), self.slot)
        for echo in ("latest", "all", "none"):
            with self.subTest(echo=echo):
                with self.assertRaises(Failure) as error:
                    self.g.claim(self.owner, self.request(3, echo))
                self.assertEqual(error.exception.code, 409)
        # A changed next question cannot use a stale alias with an explicit ID.
        stale = self.request(3, thread=None)
        stale.messages[-1]["content"][0]["text"] = "a different question"
        with self.assertRaises(Failure) as error:
            self.g.claim(self.owner, stale, self.slot.id)
        self.assertEqual(error.exception.code, 409)
        self.assertEqual(self.slot.turns, 3)


class AlmaNotificationTests(OfflineHistoryCase):
    notice = "<alma_notification>Done.</alma_notification>"

    @staticmethod
    def question(n, thread="qa123"):
        return user(
            "[Context: <reminder>Authoritative Local DateTime: sample</reminder> "
            f"THREAD ID - Your current thread ID is: {thread}.]\n\n"
            f"[Message sent-at: sample]\n\nhello {n}"
        )

    def answer(self, n, *, signed=True, notice=True):
        msg = self.reply(n, signed)
        # Alma removes the final notification without stripping any whitespace.
        msg["content"][-1]["text"] += " \n\n" + (self.notice if notice else "")
        return msg

    def request(self, n, echo="latest", *, label="qa123", thread="qa123"):
        history = []
        for i in range(1, n):
            signed = echo == "all" or (echo == "latest" and i == n - 1)
            msg = self.answer(i, signed=signed, notice=False)
            history.extend([self.question(i), assistant(msg)])
        req = self.messages_request([*history, self.question(n, thread)], stream=True)
        headers = Message()
        if label:
            headers["x-conversation-id"] = label
        identity, req.affinity = selectors(headers, self.owner)
        self.assertIsNone(identity)
        return req

    def complete(self, n, echo="latest"):
        req = self.request(n, echo)
        slot = self.g.claim(self.owner, req)
        self.assertFalse(req.import_history)
        self.assertEqual(slot.turns, n - 1)
        msg = self.answer(n)
        self.g.keep(slot, req, msg)
        self.assertEqual(msg, self.answer(n))  # Never alter the public reply.
        return slot

    def check_continuation(self, echo):
        first = self.complete(1, echo)
        self.assertIs(self.complete(2, echo), first)
        self.assertIs(self.complete(3, echo), first)
        self.restart()
        restored = self.complete(4, echo)
        self.assertEqual(restored.id, first.id)
        self.assertIs(self.complete(5, echo), restored)

    def test_all_signatures(self):
        self.check_continuation("all")

    def test_latest_signature_only(self):
        self.check_continuation("latest")

    def test_visible_text_only(self):
        self.check_continuation("none")

    def test_only_the_exact_notification_may_disappear_on_the_same_thread(self):
        first = self.complete(1)
        signature = self.request(2)
        signature.messages[1]["content"][0]["signature"] = "changed"
        edited = self.request(2)
        edited.messages[1]["content"][-1]["text"] = "edited \n\n"
        stripped = self.request(2)
        stripped.messages[1]["content"][-1]["text"] = "answer 1"
        for label, req in (
            ("signature", signature),
            ("text", edited),
            ("whitespace", stripped),
            ("absent label", self.request(2, label=None)),
            ("different label", self.request(2, label="qa456")),
            ("different thread", self.request(2, thread="qa456")),
        ):
            with self.subTest(label=label):
                req.messages[-1]["content"][0]["text"] += f" ({label})"
                try:
                    other = self.g.claim(self.owner, req)
                except Failure as exc:
                    self.assertEqual(exc.code, 409)
                else:
                    self.assertTrue(req.import_history)
                    self.assertNotEqual(other.id, first.id)
                    self.g.keep(other, req, self.answer(2))
                self.assertEqual((first.turns, first.phase), (1, "ready"))

    def test_duplicate_during_delivery_after_commit_and_after_restart(self):
        first = self.complete(1)
        self.assertIs(self.complete(2), first)
        req = self.request(3)
        self.assertIs(self.g.claim(self.owner, req), first)

        def reject_retry(echo):
            with self.assertRaises(Failure) as error:
                self.g.claim(self.owner, self.request(3, echo))
            self.assertEqual(error.exception.code, 409)

        reject_retry("latest")
        self.g.keep(first, req, self.answer(3))
        reject_retry("latest")
        self.restart()
        for echo in ("latest", "all", "none"):
            with self.subTest(echo=echo):
                reject_retry(echo)
        self.assertEqual(self.g.archive.lookup(self.owner, first.id)["turns"], 3)

    def test_notification_alias_never_replaces_the_actual_response(self):
        slot = self.complete(1)
        for i, echo in enumerate(("none", "latest", "all", "latest"), 2):
            self.assertIs(self.complete(i, echo), slot)

        # A client switching back to all original bytes can still continue.
        def original(n):
            req = self.request(n, "all")
            for message in req.messages[1:-1:2]:
                message["content"][-1]["text"] += self.notice
            return req

        self.restart()
        with self.assertRaises(Failure):
            self.g.claim(self.owner, original(5))
        req = original(6)
        self.assertEqual(self.g.claim(self.owner, req).id, slot.id)

    def test_notification_binding_survives_a_plain_unsigned_reply(self):
        slot = self.complete(1)
        self.complete(2)
        req = self.request(3)
        self.assertIs(self.g.claim(self.owner, req), slot)
        plain = self.reply(3, signed=False)
        self.g.keep(slot, req, plain)

        def next_request(label):
            req = self.request(4, label=label)
            req.messages[3]["content"].insert(0, self.reply(2)["content"][0])
            req.messages[5]["content"] = plain["content"]
            return req

        unlabelled = next_request(None)
        unlabelled.messages[-1]["content"][0]["text"] += " separate"
        self.assertNotEqual(self.g.claim(self.owner, unlabelled).id, slot.id)
        self.assertTrue(unlabelled.import_history)
        self.assertIs(self.g.claim(self.owner, next_request("qa123")), slot)

    def test_echo_is_rolled_back_with_an_incomplete_commit(self):
        req = self.request(1)
        slot = self.g.claim(self.owner, req)
        db = self.g.archive.conn
        db.execute("""CREATE TRIGGER reject_echo BEFORE INSERT ON history_echoes
            BEGIN SELECT RAISE(ABORT,'write failed'); END""")
        with self.assertRaises(Failure) as fail:
            self.g.keep(slot, req, self.answer(1))
        self.assertEqual(fail.exception.code, 503)
        self.assertFalse(db.in_transaction)
        self.assertEqual(
            db.execute("SELECT phase FROM conversations").fetchone()[0], "running"
        )
        self.assertEqual(
            db.execute("SELECT count(*) FROM history_echoes").fetchone()[0], 0
        )


class AlmaTextToolTests(OfflineHistoryCase):
    @staticmethod
    def calls(n):
        raw, echoed = [], []
        for i in range(n):
            args = {
                "command": f"printf 'marker {i} >'",
                "description": "Display marker",
            }
            if i:
                args["timeout_ms"] = 6000
            obj = {"name": "Bash", "arguments": args}
            raw.append("<tool_call>\n" + json.dumps(obj, indent=2) + "\n</tool_call>")
            args["run_in_background"] = False
            echoed.append(
                "<tool_call>" + json.dumps(obj, separators=(",", ":")) + "</tool_call>"
            )
        return "\n".join(raw), "\n\n\n".join(echoed)

    @staticmethod
    def answer(text):
        return {"content": [{"type": "text", "text": text}]}

    def begin(self, history, label="qa123"):
        req = self.messages_request(history, tools=[])
        req.affinity = digest(label) if label else None
        return req, self.g.claim(self.owner, req)

    def test_parallel_then_single_bash_returns_then_stored_history(self):
        question = AlmaNotificationTests.question
        history = [question(1)]
        req, slot = self.begin(history)
        for n in (5, 1):
            raw, view = self.calls(n)
            self.g.keep(slot, req, self.answer(raw))
            self.assertFalse(slot.pending)
            history.extend(
                [
                    assistant(self.answer(view)),
                    user(
                        "\n".join(
                            f"<tool_response>marker {j}</tool_response>"
                            for j in range(n)
                        )
                    ),
                ]
            )
            req, next_slot = self.begin(history)
            self.assertIs(next_slot, slot)
            self.assertFalse(req.live_results)
            self.assertFalse(req.import_history)
        self.g.keep(slot, req, self.answer("done" + AlmaNotificationTests.notice))
        report = "\n".join(
            repr(tuple(row))
            for row in self.g.archive.conn.execute("SELECT * FROM history_echoes")
        )
        for secret in ("marker", "qa123", "printf", "notice"):
            self.assertNotIn(secret, report)
        self.restart()
        history.extend([assistant(self.answer("done")), question(2)])
        # Alma discards whitespace-only text parts when loading the completed step.
        first = history[1]["content"][0]
        saved = first["text"]
        first["text"] = saved.replace("\n\n\n", "\n")
        req, restored = self.begin(history)
        self.assertFalse(req.import_history)
        self.assertEqual(restored.id, slot.id)
        self.g.keep(restored, req, self.answer("ok"))
        first["text"] = saved
        with self.assertRaises(Failure):
            self.begin(history)

    def test_text_calls_cannot_be_redirected_or_modified(self):
        q = AlmaNotificationTests.question(1)
        req, slot = self.begin([q])
        raw, echo = self.calls(2)
        self.g.keep(slot, req, self.answer(raw))
        response = "<tool_response>ok</tool_response>"
        for i, (change, count, label) in enumerate(
            (
                (echo, 1, "qa123"),
                (echo.replace("false", "true"), 2, "qa123"),
                (echo.replace("marker 0", "marker 7"), 2, "qa123"),
                (echo.replace("\n\n\n", "\n\n"), 2, "qa123"),
                (echo, 2, None),
                (echo, 2, "another"),
            )
        ):
            returned = "\n".join([response.replace("ok", str(i))] * count)
            req, other = self.begin(
                [q, assistant(self.answer(change)), user(returned)], label
            )
            self.assertTrue(req.import_history)
            self.assertNotEqual(other.id, slot.id)
            self.g.keep(other, req, self.answer("different"))

    def test_incomplete_tags_and_unspecified_changes_do_not_produce_aliases(self):
        from gateway import _alma_render

        raw, _ = self.calls(1)
        tag = AlmaNotificationTests.notice
        for text in (
            tag,
            "code \x60" + tag,
            "ok" + tag + tag,
            "ok" + tag + "more",
            "ok<alma_notification>open",
            "ok<alma_notification>" + ("🔵" * 501) + "</alma_notification>",
            raw + "extra",
            raw.replace("Bash", "Other"),
            raw.replace('"name":', '"name":"Other","name":'),
            raw.replace('"command":', '"run_in_background":true,"command":'),
            raw.replace('"command":', '"timeout_ms":false,"command":'),
            raw.replace("printf", r"\ud800"),
            raw * 33,
        ):
            with self.subTest(size=len(text)):
                self.assertIsNone(_alma_render(text))


class RecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = mock_model.start_mock(simulate_cache=True)
        cls.addClassCleanup(cls.mock.server_close)
        cls.addClassCleanup(cls.mock.shutdown)

    def setUp(self):
        self.calls = self.enterContext(
            patch.object(mock_model, "_reply", wraps=mock_model._reply)
        )
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.g = None
        self.restart()
        self.addCleanup(self.stop)

    def stop(self):
        if self.g:
            self.g.shutdown()
            self.g.server_close()
            self.g = None

    def restart(self):
        self.stop()
        self.g = start_gateway(
            [A],
            base_url=f"http://127.0.0.1:{self.mock.server_port}",
            port=0,
            tool_timeout=15,
            meter_path=self.root / "usage.sqlite3",
            history_dir=self.root / "history",
        )

    def call(self, path, body=None, *, sid=None, label=None, status=200):
        headers = {"Content-Type": "application/json", "x-api-key": A}
        if sid:
            headers["x-session-id"] = sid
        if label:
            headers["x-conversation-id"] = label
        with closing(HTTPConnection("127.0.0.1", self.g.server_port, timeout=35)) as c:
            c.request(
                "GET" if body is None else "POST",
                "/v1/" + path,
                json.dumps(body).encode() if body is not None else None,
                headers=headers,
            )
            with c.getresponse() as response:
                raw = response.read().decode()
                self.assertEqual(response.status, status, raw[:240])
                self.sid = response.getheader("x-session-id")
                self.receipt = response.getheader("x-request-id")
                self.history_mode = response.getheader("x-orbit-history")
                if status in (409, 410):
                    self.assertEqual(response.getheader("x-should-retry"), "false")
                return (
                    raw
                    if response.getheader("Content-Type", "").startswith(
                        "text/event-stream"
                    )
                    else json.loads(raw)
                )

    def send(self, text, *, sid=None, status=200, history=(), **extra):
        return self.call(
            "messages",
            {
                "model": "sonnet",
                "max_tokens": 512,
                "messages": [*history, user(text)],
                **extra,
            },
            sid=sid,
            status=status,
        )

    def test_legacy_cache_breakpoints_survive_resume_without_new_conflicts(self):
        terminal = runtime.Terminal

        def force_default(cmd, cwd, env, **kwargs):
            env["CLAUDE_CODE_PROMPT_CACHE_TTL"] = default
            return terminal(cmd, cwd, env, **kwargs)

        self.enterContext(patch.object(runtime, "Terminal", force_default))
        for old, default_after in (("1h", "5m"), ("5m", "1h")):
            # The loopback fixture retains explicit user blocks, like an
            # older native workspace. The mock and HOME stay isolated.
            self.restart()
            default = old
            marker = {"type": "ephemeral", "ttl": old}
            self.send([{"type": "text", "text": "old turn", "cache_control": marker}])
            sid = self.sid
            default = default_after
            for i in range(3):
                if i != 1:
                    self.restart()
                    self.g.mode = self.g.archive.mode = "live"
                reply = self.send(
                    "history?",
                    sid=sid,
                    **({"cache_control": marker} if i == 1 else {}),
                )
                self.assertIn("old turn", text_of(reply))
                wire = self.calls.call_args.args[0]
                self.assertEqual(wire["cache_control"]["ttl"], "5m")
                self.assertFalse(any("cache_control" in t for t in wire["system"]))
                self.assertEqual(
                    [
                        b["cache_control"]
                        for m in wire["messages"]
                        if isinstance(m["content"], list)
                        for b in m["content"]
                        if "cache_control" in b
                    ],
                    [marker],
                )
        self.assertEqual(self.calls.call_count, 8)

    def test_parallel_tool_return_with_late_system_context_reuses_the_cli(self):
        self.g.mode = self.g.archive.mode = "live"
        first = {
            "role": "system",
            "content": [{"type": "text", "text": "opening context"}],
            "output_config": {"effort": "xhigh"},
        }
        note = "Current model context for this turn only."
        marker = {"role": "system", "content": [{"type": "text", "text": note}]}
        messages = [user("lookup batch"), first]
        body = {
            "model": "claude-opus-5-5",
            "tools": [TOOL],
            "output_config": first["output_config"],
            "messages": messages,
        }
        reply = self.call("messages", body)
        original = self.sid
        calls = [b for b in reply["content"] if b["type"] == "tool_use"]
        self.assertEqual(len(calls), 2)
        first["content"] = "opening context"
        messages.extend(
            [
                assistant(reply),
                result(calls[1]["id"], "second"),
                marker,
                result(calls[0]["id"], "first"),
            ]
        )
        answer = self.call("messages", body)
        self.assertEqual(self.sid, original)
        self.assertEqual(self.history_mode, "tool")
        # The client's second receipt arrives first, ahead of a system block.
        self.assertEqual(text_of(answer), "result: second\nfirst")
        self.assertEqual(self.calls.call_count, 2)
        wire = self.native_dialog()
        tail = wire[-1]["content"]
        self.assertEqual([b["type"] for b in tail[:2]], ["tool_result"] * 2)
        self.assertNotIn(note, json.dumps(tail[:2]))
        outbound = self.calls.call_args.args[0]
        self.assertNotIn(note, json.dumps(outbound["system"]))
        self.assertEqual(json.dumps(outbound["messages"]).count(note), 1)
        # The official CLI can lift reminders out of the trailing user block
        # into a separate per-turn system block. Both forms follow the results.
        index = outbound["messages"].index(wire[-1])
        after = [*tail[2:], *outbound["messages"][index + 1 :]]
        self.assertIn(note, json.dumps(after))

        # The same directive is now historical and can be encoded as a string.
        marker["content"] = note
        messages.extend([assistant(answer), user("next")])
        again = self.call("messages", body)
        self.assertEqual((self.sid, self.history_mode), (original, "warm"))
        self.assertEqual(self.calls.call_count, 3)
        self.assertEqual(json.dumps(self.calls.call_args.args[0]).count(note), 1)
        self.g.saved[original].warm_until = 0
        messages.extend([assistant(again), user("last")])
        self.call("messages", body)
        self.assertEqual(self.sid, original)
        self.assertTrue(self.g.saved[original].resuming)
        self.assertEqual(self.calls.call_count, 4)
        self.assertEqual(json.dumps(self.calls.call_args.args[0]).count(note), 1)

    def test_incremental_markers_do_not_overwrite_launch_settings(self):
        self.g.mode = self.g.archive.mode = "live"
        settings = {"model": "sonnet", "system": "fixed global", "tools": [TOOL]}
        first = self.call("messages", {**settings, "messages": [user("lookup")]})
        sid = self.sid
        link = first["content"][-1]
        self.assertEqual(link["type"], "tool_use")
        note = {"role": "system", "content": "local tool reminder"}
        incremental = {**settings, "messages": [note, result(link["id"], "answer")]}
        self.call("messages", {**incremental, "system": "changed"}, sid=sid, status=409)
        self.assertEqual(self.calls.call_count, 1)
        self.call("messages", incremental, sid=sid)
        self.assertEqual((self.sid, self.history_mode), (sid, "tool"))
        self.assertEqual(self.calls.call_count, 2)
        wire = self.calls.call_args.args[0]
        self.assertNotIn(note["content"], json.dumps(wire["system"]))
        self.assertEqual(json.dumps(wire["messages"]).count(note["content"]), 1)
        self.restart()
        self.g.mode = self.g.archive.mode = "live"
        latest = {"role": "system", "content": "another reminder"}
        self.call("messages", {**settings, "messages": [user("next"), latest]}, sid=sid)
        self.assertEqual(self.sid, sid)
        wire = self.calls.call_args.args[0]
        self.assertIn("fixed global", json.dumps(wire["system"]))
        self.assertNotIn(latest["content"], json.dumps(wire["system"]))
        self.assertEqual(json.dumps(wire["messages"]).count(latest["content"]), 1)

    def test_search_then_mcp_and_resume_with_only_a_session_selector(self):
        self.g.mode = self.g.archive.mode = "live"
        name = DISCOVERED["name"]
        hidden = {**DISCOVERED, "name": "another_deferred_tool"}
        steps = iter(
            [
                ("ToolSearch", {"query": "select:" + name}, "toolu_lookup"),
                (name, {"id": "42"}, "toolu_call"),
            ]
        )

        def simulate(body):
            step = next(steps, None)
            if step is None:
                return self.calls._mock_wraps(body)
            tool, args, key = step
            return (
                {
                    "type": "tool_use",
                    "id": key,
                    "name": "mcp__slot__" + tool,
                    "input": {},
                },
                [{"type": "input_json_delta", "partial_json": json.dumps(args)}],
                "tool_use",
            )

        self.calls.side_effect = simulate
        tools = [SEARCH, hidden]
        messages = [user("discover")]
        body = {"model": "opus", "tools": tools, "messages": messages}
        find = self.call("messages", body)
        original = self.sid
        link = find["content"][-1]
        self.assertEqual(link["name"], "ToolSearch")
        tools.append(DISCOVERED)
        messages.extend(
            [
                assistant(find),
                result(link["id"], [reference(name)]),
                {"role": "system", "content": "test turn only"},
            ]
        )
        call = self.call("messages", body)
        self.assertEqual((self.sid, self.history_mode), (original, "tool"))
        lookup = call["content"][-1]
        self.assertEqual((lookup["name"], lookup["input"]), (name, {"id": "42"}))
        messages.extend([assistant(call), result(lookup["id"], "ok")])
        answer = self.call("messages", body)
        self.assertEqual((self.sid, self.history_mode), (original, "tool"))
        self.assertEqual(text_of(answer), "result: ok")
        self.assertEqual(self.calls.call_count, 3)
        for attempt in self.calls.call_args_list:
            self.assertNotIn("readOnlyHint", json.dumps(attempt.args[0]["tools"]))
        for attempt in self.calls.call_args_list[1:]:
            outgoing = attempt.args[0]
            flags = {t["name"]: t.get("defer_loading") for t in outgoing["tools"]}
            self.assertTrue(flags["mcp__slot__" + hidden["name"]])
            self.assertIsNone(flags["mcp__slot__" + name])
            self.assertEqual(
                json.dumps(outgoing["messages"]).count("test turn only"), 1
            )
            self.assertNotIn("test turn only", json.dumps(outgoing["system"]))
        self.call("messages", body, status=409)
        self.assertEqual(self.calls.call_count, 3)
        self.restart()
        self.g.mode = self.g.archive.mode = "live"
        body["messages"] = [user("continue")]
        self.call("messages", body, sid=original)
        self.assertEqual(self.sid, original)
        self.assertTrue(self.g.saved[original].resuming)
        self.assertEqual(self.calls.call_count, 4)
        flags = {
            t["name"]: t.get("defer_loading")
            for t in self.calls.call_args.args[0]["tools"]
        }
        self.assertTrue(flags["mcp__slot__" + hidden["name"]])
        self.assertIsNone(flags["mcp__slot__" + name])

    def test_native_renamed_client_tool_pair_reaches_the_same_cli_once(self):
        # Real process + synthetic model. Only the client sees the new ID.
        self.g.mode = self.g.archive.mode = "live"
        base = {"model": "sonnet", "max_tokens": 512, "tools": [TOOL]}
        history = [user("lookup")]
        label = "cli-roundtrip"
        first = self.call("messages", {**base, "messages": history}, label=label)
        original = self.sid
        (call,) = first["content"]
        self.assertTrue(call["id"].startswith("toolu_"))
        alias = "call_client_1"
        changed = assistant({"content": [{**call, "id": alias}]})
        history = [*history, changed, result(alias, "client-receipt")]
        follow = {**base, "messages": history}
        self.call("messages", follow, label="another-client", status=409)
        self.call("messages", follow, status=409)
        self.assertEqual(self.calls.call_count, 1)
        final = self.call("messages", follow, label=label)
        self.assertEqual((self.sid, self.history_mode), (original, "tool"))
        self.assertEqual(text_of(final), "result: client-receipt")
        self.call("messages", follow, label=label, status=409)
        self.assertEqual(self.calls.call_count, 2)
        self.restart()
        self.call("messages", follow, label=label, status=409)
        reply = self.call(
            "messages",
            {**base, "messages": [*history, assistant(final), user("after")]},
            label=label,
        )
        self.assertEqual(self.sid, original)
        self.assertEqual(text_of(reply), "echo: after")
        self.assertEqual(self.calls.call_count, 3)

    def test_native_tool_echo_can_add_declared_defaults_then_resume(self):
        # Alma expands optional defaults in its echoed tool_use, even when
        # the provider streamed only the required properties.
        self.g.mode = self.g.archive.mode = "live"
        schema = {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "offset": {"type": "integer", "default": 1},
                "limit": {"type": "integer", "default": 3},
            },
            "required": ["id"],
        }
        tools = [{**TOOL, "input_schema": schema}]
        first = self.send("remember", tools=tools)
        original_id = self.sid
        history = [user("remember"), assistant(first)]
        reply = self.send("lookup order 42", history=history, tools=tools)
        self.assertEqual(self.sid, original_id)
        (call,) = reply["content"]
        self.assertEqual(call["input"], {"id": "42"})
        before = [*history, user("lookup order 42")]
        echo = assistant({"content": [{**call, "input": {"id": "42", "offset": 1}}]})
        returned = result(call["id"], "test file")
        follow = [*before, echo, returned]
        count = self.calls.call_count
        for values in (
            {"id": "42", "offset": 2},
            {"id": "42", "offset": True},
            {"id": "42", "offset": "1"},
            {"id": "43", "offset": 1},
            {"id": "42", "unknown": 1},
            {"offset": 1},
        ):
            with self.subTest(values=values):
                invalid = assistant({"content": [{**call, "input": values}]})
                self.send(
                    returned["content"],
                    history=[*before, invalid],
                    tools=tools,
                    status=409,
                )
        self.assertEqual(self.calls.call_count, count)
        answer = self.send(returned["content"], history=follow[:-1], tools=tools)
        self.assertEqual(self.history_mode, "tool")
        self.assertEqual(self.sid, original_id)
        self.assertEqual(text_of(answer), "result: test file")
        self.send(returned["content"], history=follow[:-1], tools=tools, status=409)
        self.assertEqual(self.calls.call_count, count + 1)
        transcript = [*follow, assistant(answer)]
        self.send("history?", history=transcript, tools=tools)
        self.assertEqual(self.history_mode, "warm")
        self.assertEqual(self.sid, original_id)

    def alma_bash_request(self):
        self.g.mode = self.g.archive.mode = "live"
        tools = [ALMA_BASH]
        args = {"command": "echo page", "description": "Show one page"}
        block = {
            "type": "tool_use",
            "name": "mcp__slot__Bash",
            "id": "toolu_page",
            "input": {},
        }
        delta = {"type": "input_json_delta", "partial_json": json.dumps(args)}
        # Only the model is stubbed. The CLI bridges the call to the client.
        self.calls.return_value = (block, [delta], "tool_use")
        reply = self.send("read pages", tools=tools)
        self.calls.reset_mock(return_value=True)
        (call,) = reply["content"]
        self.assertEqual(call["name"], "Bash")
        self.assertEqual(call["input"], args)
        call["input"]["run_in_background"] = False
        return [user("read pages"), assistant(reply)], call

    def test_alma_foreground_bash_result_commits_once_and_survives_restart(self):
        history, call = self.alma_bash_request()
        sid = self.sid
        tools = [ALMA_BASH]
        returned = result(call["id"], "END OF MESSAGE PAGES")
        with patch.dict(call["input"], command="echo changed"):
            self.send(returned["content"], history=history, tools=tools, status=409)
        self.calls.assert_not_called()
        answer = self.send(returned["content"], history=history, tools=tools)
        self.assertEqual((self.sid, self.history_mode), (sid, "tool"))
        self.assertEqual(text_of(answer), "result: END OF MESSAGE PAGES")
        self.send(returned["content"], history=history, tools=tools, status=409)
        self.assertEqual(self.calls.call_count, 1)
        self.restart()
        self.g.mode = self.g.archive.mode = "live"
        self.send(
            "continue", history=[*history, returned, assistant(answer)], tools=tools
        )
        self.assertEqual(self.sid, sid)

    def test_native_cache_owner_persists_after_gateway_restart(self):
        self.g.mode = self.g.archive.mode = "live"
        self.send("native")
        sid = self.sid
        self.restart()
        self.g.mode = self.g.archive.mode = "live"
        self.assertIn("native", text_of(self.send("history?", sid=sid)))
        self.assertFalse(self.g.saved[sid].legacy_cache)
        self.assertNotIn("cache_control", self.calls.call_args.args[0])

    def native_dialog(self):
        # The unmodified CLI also inserts scoped system markers between turns.
        wire = self.calls.call_args.args[0]["messages"]
        self.assertTrue(
            all(
                set(m) <= {"role", "content", "output_config"}
                for m in wire
                if m["role"] == "system"
            )
        )
        return [m for m in wire if m["role"] != "system"]

    def test_native_full_history_uses_real_roles_once_then_warm_and_cold_resume(self):
        self.g.mode = self.g.archive.mode = "live"
        history = [
            user("apple-绿"),
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": "never-import-this",
                        "signature": "test",
                    },
                    {"type": "text", "text": "prior-answer"},
                ],
            },
        ]
        # A named unused process cannot replace the imported context.
        blank = self.g.prepare_session(
            digest(A), {"auto_claim": True, "max_tokens": 512}
        )["id"]
        reply = self.send("history?", history=history)
        sid = self.sid
        self.assertNotEqual(sid, blank)
        self.assertEqual(self.history_mode, "imported")
        self.assertEqual(text_of(reply).splitlines(), ["apple-绿", "history?"])
        wire = self.native_dialog()
        self.assertEqual([m["role"] for m in wire], ["user", "assistant", "user"])
        self.assertEqual(mock_model._text(wire[1]["content"]), "prior-answer")
        self.assertNotIn("never-import-this", json.dumps(wire))
        slot = self.g.saved[sid]
        self.assertFalse(list(slot.folder.glob("*.jsonl")))
        self.assertEqual((slot.turns, slot.resume_count), (1, 0))
        self.assertEqual(self.calls.call_count, 1)
        self.send("history?", history=history, status=409)
        history[1]["content"].pop(0)
        history.extend([user("history?"), assistant(reply)])
        reply = self.send("warm", history=history)
        self.assertEqual(self.history_mode, "warm")
        self.assertEqual(self.sid, sid)
        self.assertTrue(self.g.saved[sid].reused)
        history.extend([user("warm"), assistant(reply)])
        self.restart()
        self.g.mode = self.g.archive.mode = "live"
        reply = self.send("cold history?", history=history)
        self.assertEqual(self.history_mode, "resumed")
        self.assertEqual(self.sid, sid)
        self.assertEqual(
            text_of(reply).splitlines(),
            ["apple-绿", "history?", "warm", "cold history?"],
        )
        self.assertEqual(self.calls.call_count, 3)
        self.assertEqual(self.call("overview")["totals"]["requests"], 3)

    def test_native_changed_system_forks_only_without_an_explicit_selector(self):
        self.g.mode = self.g.archive.mode = "live"
        first = self.send("remember this", system="old instruction")
        original = self.sid
        history = [user("remember this"), assistant(first)]
        self.send(
            "new", history=history, system="new instruction", sid=original, status=409
        )
        reply = self.send("new history?", history=history, system="new instruction")
        self.assertNotEqual(self.sid, original)
        self.assertEqual(text_of(reply).splitlines(), ["remember this", "new history?"])
        wire = self.calls.call_args.args[0]
        self.assertIn("new instruction", mock_model._text(wire["system"]))
        self.assertNotIn("old instruction", json.dumps(wire))
        self.restart()
        self.g.mode = self.g.archive.mode = "live"
        self.send("new history?", history=history, system="clock changed", status=409)
        reply = self.send("original history?", sid=original, system="old instruction")
        self.assertEqual(
            text_of(reply).splitlines(), ["remember this", "original history?"]
        )
        self.assertEqual(self.calls.call_count, 3)

    def test_native_import_keeps_inline_media_and_does_not_duplicate_an_attachment(
        self,
    ):
        self.g.mode = self.g.archive.mode = "live"
        document = block("application/pdf", pdf())
        history = [
            user([IMAGE, document, {"type": "text", "text": "attachments"}]),
            {"role": "assistant", "content": "received"},
        ]
        self.send("history?", history=history)
        self.assertEqual(self.history_mode, "imported")
        first = self.native_dialog()[0]
        media = [
            v["source"] for v in first["content"] if v["type"] in ("image", "document")
        ]
        self.assertEqual(media, [IMAGE["source"], document["source"]])
        self.assertEqual(self.calls.call_count, 1)

    def test_native_split_parallel_results_are_delivered_exactly_once(self):
        self.g.mode = self.g.archive.mode = "live"
        reply = self.send("lookup batch", tools=[TOOL])
        slot = self.sid
        calls = [v for v in reply["content"] if v["type"] == "tool_use"]
        self.assertEqual(len(calls), 2)
        messages = [user("lookup batch"), assistant(reply)]
        body = {
            "model": "sonnet",
            "max_tokens": 512,
            "tools": [TOOL],
            "messages": messages,
        }
        messages.append(result(calls[1]["id"], "one result"))
        self.call("messages", body, status=409)
        self.assertEqual(self.calls.call_count, 1)
        messages.append(result(calls[0]["id"], "other result"))
        answer = self.call("messages", body)
        self.assertEqual((self.sid, self.history_mode), (slot, "tool"))
        self.assertEqual(text_of(answer), "result: one result\nother result")
        for attempt in self.calls.call_args_list:
            self.assertNotIn("readOnlyHint", json.dumps(attempt.args[0]["tools"]))
        self.assertNotIn("readOnlyHint", json.dumps(reply))
        self.assertNotIn("readOnlyHint", json.dumps(answer))
        self.call("messages", body, status=409)
        self.assertEqual(self.calls.call_count, 2)
        messages.extend([assistant(answer), user("finished")])
        self.call("messages", body)
        self.assertEqual(self.sid, slot)
        self.assertEqual(self.calls.call_count, 3)

    def test_short_parallel_results_rejoin_the_original_labeled_process_once(self):
        self.g.mode = self.g.archive.mode = "live"
        body = {
            "model": "sonnet",
            "max_tokens": 512,
            "tools": [TOOL],
            "messages": [user("lookup batch")],
        }
        reply = self.call("messages", body, label="same-client")
        original = self.sid
        ids = [b["id"] for b in reply["content"] if b["type"] == "tool_use"]
        self.assertEqual(len(ids), 2)
        returned = {
            **body,
            "messages": [
                result(key, "receipt-" + str(i)) for i, key in enumerate(reversed(ids))
            ],
        }
        self.call("messages", returned, status=409)
        self.call("messages", returned, label="other-client", status=409)
        self.call(
            "messages",
            {**returned, "messages": [*returned["messages"], user("extra")]},
            label="same-client",
            status=409,
        )
        self.assertEqual(self.calls.call_count, 1)
        answer = self.call("messages", returned, label="same-client")
        self.assertEqual((self.sid, self.history_mode), (original, "tool"))
        self.assertEqual(text_of(answer), "result: receipt-0\nreceipt-1")
        self.call("messages", returned, label="same-client", status=409)
        self.assertEqual(self.calls.call_count, 2)

    def test_short_results_keep_chat_and_responses_distinct_under_one_label(self):
        self.g.mode = self.g.archive.mode = "live"
        fn = {
            "name": TOOL["name"],
            "description": TOOL["description"],
            "parameters": TOOL["input_schema"],
        }
        chat = {"model": "sonnet", "tools": [{"type": "function", "function": fn}]}
        responses = {"model": "sonnet", "tools": [{"type": "function", **fn}]}
        label = "same-client"
        first = self.call(
            "chat/completions", {**chat, "messages": [user("lookup")]}, label=label
        )
        chat_id = self.sid
        first_id = first["choices"][0]["message"]["tool_calls"][0]["id"]
        second = self.call("responses", {**responses, "input": "lookup"}, label=label)
        responses_id = self.sid
        second_id = next(
            v["call_id"] for v in second["output"] if v["type"] == "function_call"
        )
        self.assertNotEqual(chat_id, responses_id)
        self.assertNotEqual(first_id, second_id)

        def chat_reply(key, status):
            item = {"role": "tool", "tool_call_id": key, "content": "received"}
            return self.call(
                "chat/completions",
                {**chat, "messages": [item]},
                label=label,
                status=status,
            )

        def responses_reply(key, status):
            item = {
                "type": "function_call_output",
                "call_id": key,
                "output": "received",
            }
            return self.call(
                "responses", {**responses, "input": [item]}, label=label, status=status
            )

        chat_reply(second_id, 409)
        responses_reply(first_id, 409)
        self.assertEqual(self.calls.call_count, 2)
        for deliver, key, expected in (
            (responses_reply, second_id, responses_id),
            (chat_reply, first_id, chat_id),
        ):
            self.assertIn("received", json.dumps(deliver(key, 200)))
            self.assertEqual((self.sid, self.history_mode), (expected, "tool"))
            deliver(key, 409)
        self.assertEqual(self.calls.call_count, 4)

    def test_native_completed_tool_pairs_import_as_data_never_bridge_events(self):
        self.g.mode = self.g.archive.mode = "live"

        def call(i):
            return {
                "type": "tool_use",
                "name": TOOL["name"],
                "id": i,
                "input": {"id": "42"},
            }

        history = [
            user("lookup"),
            assistant({"content": [call("toolu_a"), call("toolu_b")]}),
            result("toolu_a", "receipt-a"),
            result("toolu_b", "receipt-b"),
            {"role": "assistant", "content": "all done"},
        ]
        self.send("next", tools=[TOOL], history=history)
        self.assertEqual(self.calls.call_count, 1)
        self.assertFalse(self.g.saved[self.sid].pending)
        wire = self.native_dialog()
        self.assertEqual(
            [m["role"] for m in wire],
            ["user", "assistant", "user", "assistant", "user"],
        )
        calls = [v for v in wire[1]["content"] if v["type"] == "tool_use"]
        returns = [v for v in wire[2]["content"] if v["type"] == "tool_result"]
        self.assertEqual([v["name"] for v in calls], ["mcp__slot__order_status"] * 2)
        self.assertEqual([v["tool_use_id"] for v in returns], ["toolu_a", "toolu_b"])
        for text in ("receipt-a", "receipt-b"):
            self.assertEqual(json.dumps(wire).count(text), 1)
        for bad in (
            history[:2],
            history[1:],
            [*history[:3], history[-1]],
            [*history[:3], history[2], history[-1]],
            [user("bad"), assistant({"content": [call("../file")]})],
            [user("bad"), assistant({"content": [{"type": "server_tool_use"}]})],
        ):
            self.send("next", history=bad, status=400)
        self.send(
            result("toolu_a", "receipt-a")["content"], history=history[:2], status=409
        )
        self.assertEqual(self.calls.call_count, 1)

    def test_import_closes_missing_historical_results_without_running_tools(self):
        self.g.mode = self.g.archive.mode = "live"
        past = [
            user("previous task"),
            assistant({"content": [HistoryImportTests.call("toolu_import")]}),
        ]
        self.send("new question", tools=[TOOL], history=past)
        self.assertEqual(self.history_mode, "imported")
        self.assertEqual(self.calls.call_count, 1)
        self.assertFalse(self.g.saved[self.sid].pending)
        wire = self.native_dialog()
        parts = [
            block
            for row in wire
            if isinstance(row["content"], list)
            for block in row["content"]
        ]
        tool_results = [block for block in parts if block["type"] == "tool_result"]
        self.assertEqual(len(tool_results), 1)
        self.assertEqual(tool_results[0]["tool_use_id"], "toolu_import")
        self.assertTrue(tool_results[0]["is_error"])
        self.assertEqual(json.dumps(wire).count("new question"), 1)
        self.send("new question", tools=[TOOL], history=past, status=409)
        self.assertEqual(self.calls.call_count, 1)

    def test_native_resumed_client_with_a_new_effort_marker(self):
        self.g.mode = self.g.archive.mode = "live"
        old = {
            "role": "system",
            "content": "remember system",
            "output_config": {"effort": "xhigh"},
        }
        new = {"role": "system", "content": [], "output_config": {"effort": "high"}}
        body = {
            "model": "sonnet",
            "messages": [user("remember user"), old],
            "output_config": old["output_config"],
        }
        a = self.call("messages", body)
        sid = self.sid
        body["messages"].extend([assistant(a), user("history?"), new])
        body["output_config"] = new["output_config"]
        answer = self.call("messages", body)
        self.assertNotEqual(sid, self.sid)
        self.assertEqual(text_of(answer).splitlines(), ["remember user", "history?"])
        self.assertIn(
            "remember system", mock_model._text(self.calls.call_args.args[0]["system"])
        )
        fork = self.sid
        body["messages"].extend([assistant(answer), user("and again")])
        self.call("messages", body)
        self.assertEqual(self.sid, fork)
        self.assertTrue(self.g.saved[fork].reused)
        self.assertEqual(self.calls.call_count, 3)

    def test_large_system_blocks_reach_cli_on_first_turn_and_cold_resume(self):
        first = "system-only start\n" + "测试🌍" * 14_000
        end = "\nsystem-only end"
        blocks = [
            {"type": "text", "text": first, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": end},
        ]
        self.send("first", model="opus", system=blocks)
        sid = self.sid
        self.restart()
        self.send("wrong", model="opus", sid=sid, system=first + "changed", status=409)
        answer = self.send("history?", model="opus", sid=sid, system=first + end)
        self.assertEqual(self.sid, sid)
        self.assertEqual(text_of(answer).splitlines(), ["first", "history?"])
        self.assertEqual(self.calls.call_count, 2)
        for call in self.calls.call_args_list:
            body = call.args[0]
            self.assertTrue(first + end in mock_model._text(body["system"]))
            self.assertNotIn("system-only", json.dumps(body["messages"]))

    def test_restart_and_reclaim_by_id_and_exact_full_history(self):
        a = self.send("first 绿")
        sid, receipt = self.sid, self.receipt
        self.restart()
        summary = self.call("overview?limit=3")
        (row,) = summary["sessions"]
        self.assertEqual(
            (row["state"], row["last_request_id"], row["pid"]),
            ("archived", receipt, None),
        )
        self.assertEqual(summary["history"]["saved"], 1)
        self.assertTrue(row["can_resume_probe"])
        self.send("wrong", sid=sid, model="haiku", status=409)
        self.send("bad", sid=sid, system="changed", status=409)
        self.assertEqual(self.calls.call_count, 1)
        b = self.send("second", history=[user("first 绿"), assistant(a)])
        self.assertEqual(self.sid, sid)
        self.assertIn("second", text_of(b))
        self.restart()
        reply = self.send("history?", sid=sid)
        self.assertEqual(self.sid, sid)
        self.assertEqual(
            text_of(reply).splitlines(), ["first 绿", "second", "history?"]
        )
        report = self.call("overview")
        self.assertEqual(report["totals"]["requests"], 3)
        self.assertEqual(report["history"]["resumed"], 2)
        self.assertEqual(self.calls.call_count, 3)

    def test_import_complete_openai_histories_preserves_client_ids_and_receipts(self):
        self.g.mode = self.g.archive.mode = "live"
        for path, key in (("chat/completions", "messages"), ("responses", "input")):
            with self.subTest(path=path):
                rows = [
                    user("external"),
                    {"role": "assistant", "content": "existing answer"},
                    user("history?"),
                ]
                body = {"model": "sonnet", key: rows}
                reply = self.call(path, body)
                self.assertEqual(self.history_mode, "imported")
                sid = self.sid
                result = (
                    reply["choices"][0]["message"]["content"]
                    if path == "chat/completions"
                    else reply["output"][0]["content"][0]["text"]
                )
                self.assertEqual(result, "external\nhistory?")
                self.call(path, body, status=409)
                if path == "responses":
                    self.call(
                        path,
                        {
                            "model": "sonnet",
                            "input": "next",
                            "previous_response_id": "resp_unknown",
                        },
                        status=409,
                    )
                self.call(
                    path,
                    {
                        **body,
                        key: [
                            *rows,
                            {"role": "assistant", "content": result},
                            user("next"),
                        ],
                    },
                )
                self.assertEqual(self.sid, sid)
                self.assertEqual(self.history_mode, "warm")
        self.assertEqual(self.calls.call_count, 4)

    def test_chat_and_responses_resume_and_consumed_response_is_not_replayed(self):
        chat = "chat/completions"
        a = self.call(chat, {"model": "sonnet", "messages": [user("chartreuse")]})
        first = self.sid
        b = self.call("responses", {"model": "sonnet", "input": "orange"})
        second = self.sid
        self.assertNotEqual(first, second)
        live = {row["id"]: row for row in self.call("sessions")["data"]}
        self.assertEqual(live[first]["path"], "/v1/chat/completions")
        self.assertEqual(live[second]["path"], "/v1/responses")
        self.assertTrue(all(r["can_resume_probe"] for r in live.values()))
        # The previous UI marked every OpenAI session as incompatible.
        self.g.archive.conn.execute("UPDATE conversations SET can_chat=0")
        self.restart()
        cold = self.call("sessions?view=history")["data"]
        self.assertEqual({r["id"] for r in cold}, {first, second})
        self.assertTrue(all(r["can_resume_probe"] for r in cold))
        self.assertEqual(self.calls.call_count, 2)
        next_chat = self.call(
            chat,
            {
                "model": "sonnet",
                "messages": [
                    user("chartreuse"),
                    a["choices"][0]["message"],
                    user("history?"),
                ],
            },
        )
        self.assertEqual(self.sid, first)
        self.assertEqual(
            next_chat["choices"][0]["message"]["content"], "chartreuse\nhistory?"
        )
        query = {
            "model": "sonnet",
            "input": "history?",
            "previous_response_id": b["id"],
        }
        next_response = self.call("responses", query)
        self.assertEqual(self.sid, second)
        self.assertEqual(
            next_response["output"][0]["content"][0]["text"], "orange\nhistory?"
        )
        self.restart()
        self.call("responses", query, status=409)
        self.send("wrong protocol", sid=first, status=409)
        self.assertEqual(self.calls.call_count, 4)

    def test_responses_omitted_catalog_is_live_only_and_cannot_change_owner_or_label(
        self,
    ):
        tools = [
            {"type": "function", "name": "lookup", "parameters": TOOL["input_schema"]}
        ]
        label = "synthetic-history"
        result = self.call(
            "responses",
            {"input": "initial", "tools": tools, "model": "sonnet"},
            label=label,
        )
        identity = self.sid
        slot = self.g.saved[identity]
        previous = result["id"]
        self.assertEqual(
            json.loads(
                self.g.response_catalog(slot.owner, slot.affinity, previous, {})
            ),
            tools,
        )
        for owner, binding in (
            (digest("wrong-owner"), slot.affinity),
            (slot.owner, None),
            (slot.owner, digest("different-label")),
        ):
            self.assertIsNone(self.g.response_catalog(owner, binding, previous, {}))
        with patch.object(self.g, "login_epoch", self.g.login_epoch + 1):
            self.assertIsNone(
                self.g.response_catalog(slot.owner, slot.affinity, previous, {})
            )
        with patch.object(slot, "deadline", 0):
            self.assertIsNone(
                self.g.response_catalog(slot.owner, slot.affinity, previous, {})
            )
        query = {"input": "history?", "previous_response_id": previous}
        self.call("responses", query, label="changed", status=409)
        self.call("responses", query, status=409)
        self.assertEqual(self.calls.call_count, 1)
        reply = self.call("responses", query, label=label)
        self.assertEqual(self.sid, identity)
        self.assertEqual(reply["tools"], tools)
        query["previous_response_id"] = reply["id"]
        self.restart()
        self.call("responses", query, label=label, status=409)
        self.assertEqual(self.calls.call_count, 2)
        reply = self.call("responses", {**query, "tools": tools}, label=label)
        self.assertEqual(self.sid, identity)
        self.assertIn("initial", reply["output"][0]["content"][0]["text"])
        self.assertEqual(self.calls.call_count, 3)

    def test_responses_catalog_is_fenced_on_real_login_refresh_and_late_completion(
        self,
    ):
        self.g.mode = self.g.archive.mode = "live"
        tools = [
            {"type": "function", "name": "lookup", "parameters": TOOL["input_schema"]}
        ]
        body = {"model": "sonnet", "input": "scope", "tools": tools}
        response = self.call("responses", body)
        slot = self.g.saved[self.sid]
        self.assertIsNotNone(slot.response_catalog)
        self.g._refresh_signed_in_standby()
        self.assertEqual(slot.login_epoch, self.g.login_epoch)
        self.assertIsNone(slot.response_catalog)
        self.call(
            "responses",
            {"input": "test", "previous_response_id": response["id"]},
            status=409,
        )
        keep = self.g.keep

        def before_commit(*args, **kwargs):
            self.g._refresh_signed_in_standby()
            return keep(*args, **kwargs)

        with patch.object(self.g, "keep", side_effect=before_commit):
            response = self.call("responses", body)
        self.assertIsNone(self.g.saved[self.sid].response_catalog)
        self.call(
            "responses",
            {"input": "test", "previous_response_id": response["id"]},
            status=409,
        )
        self.assertEqual(self.calls.call_count, 2)

    def test_responses_catalog_pressure_does_not_remove_a_pending_tool(self):
        tools = [
            {"type": "function", "name": "lookup", "parameters": TOOL["input_schema"]}
        ]
        with patch("gateway.MAX_RESPONSE_CATALOGS", 1):
            first = self.call("responses", {"input": "lookup", "tools": tools})
            original = self.sid
            call = next(v for v in first["output"] if v["type"] == "function_call")
            other = self.call("responses", {"input": "other", "tools": tools})
            self.assertNotEqual(self.sid, original)
            latest = self.g.saved[self.sid]
            self.assertEqual(json.loads(latest.response_catalog), tools)
            self.assertEqual(latest.response_id, other["id"])
            self.assertIsNone(self.g.saved[original].response_catalog)
            follow = {
                "previous_response_id": first["id"],
                "input": [
                    {
                        "type": "function_call_output",
                        "call_id": call["call_id"],
                        "output": "original only",
                    }
                ],
            }
            self.call("responses", follow, status=409)
            self.assertTrue(self.g.saved[original].pending)
            reply = self.call("responses", {**follow, "tools": tools})
            self.assertEqual(self.sid, original)
            self.assertIn("result: original only", json.dumps(reply))
            self.assertIsNone(latest.response_catalog)
            self.assertEqual(self.calls.call_count, 3)

    def test_probe_requires_exact_plain_profile_for_each_route(self):
        chat = "chat/completions"
        self.call(
            chat,
            {"model": "sonnet", "messages": [user("one")], "reasoning_effort": "low"},
        )
        effort = self.sid
        self.call(
            "responses",
            {"model": "sonnet", "input": "two", "instructions": "answer briefly"},
        )
        custom = self.sid
        rows = self.call("sessions")["data"]
        self.assertEqual({r["id"] for r in rows}, {effort, custom})
        self.assertFalse(any(r["can_resume_probe"] for r in rows))
        # An obsolete can_chat bit cannot override the actual profile.
        self.g.archive.conn.execute("UPDATE conversations SET can_chat=1")
        self.restart()
        self.assertFalse(
            any(r["can_resume_probe"] for r in self.call("sessions")["data"])
        )
        self.call(
            chat, {"model": "sonnet", "messages": [user("x")]}, sid=effort, status=409
        )
        self.call(
            "responses", {"model": "sonnet", "input": "x"}, sid=custom, status=409
        )
        self.assertEqual(self.calls.call_count, 2)

    def test_tool_wait_after_restart_never_replays_or_accepts_late_results(self):
        waiting = self.send("lookup", tools=[TOOL])
        sid = self.sid
        call = waiting["content"][0]["id"]
        self.assertEqual(self.g.saved[sid].phase, "waiting_tool")
        self.restart()
        reply = self.send(
            result(call, "arrived")["content"], tools=[TOOL], sid=sid, status=409
        )
        self.assertIn("Do not replay", reply["error"]["message"])
        self.send("continue", tools=[TOOL], sid=sid, status=409)
        report = self.call("overview")
        self.assertEqual(report["history"]["interrupted"], 1)
        self.assertEqual(report["history"]["waiting_tool"], 0)
        self.assertEqual(report["sessions"][0]["reason"], "tool_interrupted")
        self.assertEqual(report["totals"]["requests"], 1)
        self.assertEqual(self.calls.call_count, 1)

    def test_completed_tool_can_recover_but_old_results_are_rejected(self):
        tool = self.send("lookup", tools=[TOOL])
        sid = self.sid
        content = result(tool["content"][0]["id"], "delivered")["content"]
        reply = self.send(content, sid=sid, tools=[TOOL])
        self.assertEqual(text_of(reply), "result: delivered")
        self.restart()
        self.send(content, sid=sid, tools=[TOOL], status=409)
        resumed = self.send("history?", sid=sid, tools=[TOOL])
        self.assertEqual(self.sid, sid)
        self.assertIn("lookup", text_of(resumed))
        self.assertEqual(self.calls.call_count, 3)

    def test_alma_timeout_before_service_tick_matches_post_restart_behavior(self):
        history, call = self.alma_bash_request()
        old = self.sid
        fresh = [
            *result(call["id"], "PAGE-RECEIPT")["content"],
            {
                "type": "text",
                "text": (
                    "[Context: <reminder>Authoritative Local DateTime: sample</reminder>"
                    " THREAD ID - Your current thread ID is: test.]"
                    "\n[Message sent-at: sample]"
                ),
            },
            {"type": "text", "text": "Continue without executing it again"},
        ]
        with (
            patch.object(self.g, "service_actions", return_value=None),
            patch.object(runtime.Slot, "deliver", side_effect=AssertionError),
        ):
            with self.g.lock:
                self.g.saved[old].deadline = 0
            self.send(fresh, history=history, tools=[ALMA_BASH])
            self.assertNotEqual(self.sid, old)
            self.assertEqual(self.history_mode, "imported")
            self.send(fresh, history=history, tools=[ALMA_BASH], status=409)
        self.assertEqual(self.calls.call_count, 1)

    def test_alma_new_turn_after_tool_timeout_seeds_results_without_redelivery(self):
        history, call = self.alma_bash_request()
        tools = [ALMA_BASH]
        old = self.sid
        self.g.saved[old].deadline = 0
        self.g.service_actions()
        self.assertEqual(self.call("sessions")["data"][0]["reason"], "tool_timeout")
        self.restart()
        self.g.mode = self.g.archive.mode = "live"
        returned = result(call["id"], "PAGE-RECEIPT")["content"]
        context = {
            "type": "text",
            "text": (
                "[Context: <reminder>Authoritative Local DateTime: sample</reminder>"
                " THREAD ID - Your current thread ID is: test.]"
                "\n[Message sent-at: sample]"
            ),
        }
        question = {
            "type": "text",
            "text": "Continue without executing it again",
            "cache_control": {"type": "ephemeral"},
        }
        fresh = [*returned, context, question]
        reminder = {
            "type": "text",
            "text": "<system-reminder>continue</system-reminder>",
        }
        expired = self.send(returned, history=history, tools=tools, status=410)
        self.assertEqual(expired["error"]["type"], "invalid_request_error")
        self.assertIn("expired", expired["error"]["message"])
        with patch.dict(returned[0], tool_use_id="toolu_other"):
            self.send(returned, history=history, tools=tools, status=409)
        for invalid in (
            [*returned, reminder],
            [*returned, question],
            [*returned, context, reminder],
        ):
            self.send(invalid, history=history, tools=tools, status=409)
        # Merging adjacent user messages must not disguise extra input
        # as part of the new question.
        self.send(
            [{"type": "text", "text": "extra"}, context, question],
            history=[*history, user(returned)],
            tools=tools,
            status=409,
        )
        self.send(fresh, history=history, tools=tools, sid=old, status=409)
        for changed in (dict(model="opus"), dict(system="other"), dict(max_tokens=24)):
            self.send(fresh, history=history, tools=tools, status=409, **changed)
        with patch.dict(call["input"], command="echo changed"):
            self.send(fresh, history=history, tools=tools, status=409)
        with patch.dict(returned[0], tool_use_id="toolu_other"):
            self.send(fresh, history=history, tools=tools, status=409)
        self.calls.assert_not_called()
        with patch.object(runtime.Slot, "deliver", side_effect=AssertionError):
            answer = self.send(fresh, history=history, tools=tools)
        new = self.sid
        self.assertNotEqual(old, new)
        self.assertEqual(self.history_mode, "imported")
        self.assertEqual(self.calls.call_count, 1)
        wire = json.dumps(self.native_dialog())
        for item in ("PAGE-RECEIPT", question["text"], "mcp__slot__Bash"):
            self.assertEqual(wire.count(item), 1, item)
        self.send(fresh, history=history, tools=tools, status=409)
        with patch.dict(question, text="retry with changes"):
            self.send(fresh, history=history, tools=tools, status=409)
        self.send(returned, history=history, tools=tools, status=409)
        self.assertEqual(self.calls.call_count, 1)
        transcript = [*history, user(fresh), assistant(answer)]
        self.send("continue", history=transcript, tools=tools)
        self.assertEqual((self.sid, self.history_mode), (new, "warm"))
        self.g.release(digest(A), new)
        self.restart()
        self.g.mode = self.g.archive.mode = "live"
        self.send(fresh, history=history, tools=tools, status=409)
        self.assertEqual(self.calls.call_count, 2)

    def test_alma_memory_after_timeout_only_sends_the_last_complete_question(self):
        def text(value):
            return {"type": "text", "text": value}

        context = (
            "[Context: <reminder>Authoritative Local DateTime: 2026-12-27 "
            "12:00:00</reminder> THREAD ID - Your current thread ID is: qa123.]"
        )
        stamp = "[Message sent-at: 2026-12-27 12:00:00 Sun (UTC)]"
        memory = text(context + "\n\n## Current memory\nLATEST-MEMORY")
        sent = text(stamp)
        question = text("Answer LATEST-QUESTION without calling a tool")
        latest = [memory, sent, question]
        earlier = [
            text(context + "\n\n## Earlier memory\nOLD-MEMORY"),
            sent,
            text("OLD-QUESTION-1"),
            text(context + "\n" + stamp),
            text("OLD-QUESTION-2"),
        ]
        for prior in ([], earlier):
            with self.subTest(earlier_questions=bool(prior)):
                history, call = self.alma_bash_request()
                old = self.sid
                self.g.saved[old].deadline = 0
                self.g.service_actions()
                self.restart()
                self.g.mode = self.g.archive.mode = "live"
                tools = [ALMA_BASH]
                returned = result(call["id"], "MEMORY-RECEIPT")["content"]
                if not prior:
                    wrong_thread = text(memory["text"].replace("qa123", "qa456"))
                    reminder = text("<system-reminder>continue</system-reminder>")
                    for invalid in (
                        [reminder, *latest],
                        [memory, reminder, question],
                        [memory, text(stamp + " extra instructions"), question],
                        [memory, sent],
                        [memory, sent, reminder],
                        [text("unrelated old instruction"), *latest],
                        [*earlier, wrong_thread, sent, question],
                        [*earlier, memory, sent],
                        [memory, sent, *latest],
                    ):
                        self.send(
                            [*returned, *invalid],
                            history=history,
                            tools=tools,
                            status=409,
                        )
                    self.calls.assert_not_called()
                fresh = [*returned, *prior, *latest]
                with (
                    patch.object(runtime.Slot, "deliver", side_effect=AssertionError),
                    patch.object(runtime.Slot, "feed", wraps=runtime.Slot.feed) as feed,
                ):
                    answer = self.send(fresh, history=history, tools=tools)
                new = self.sid
                self.assertNotEqual(new, old)
                self.assertEqual(self.history_mode, "imported")
                feed.assert_called_once()
                live = json.dumps(feed.call_args.args[-1])
                self.assertNotIn("MEMORY-RECEIPT", live)
                wire = json.dumps(self.native_dialog())
                for payload in (live, wire):
                    self.assertNotIn("OLD-QUESTION", payload)
                    self.assertNotIn("OLD-MEMORY", payload)
                    self.assertEqual(payload.count(stamp), 1)
                    self.assertEqual(payload.count("LATEST-MEMORY"), 1)
                    self.assertEqual(payload.count("LATEST-QUESTION"), 1)
                self.assertEqual(wire.count("MEMORY-RECEIPT"), 1)
                self.assertEqual(wire.count("mcp__slot__Bash"), 1)
                self.send(fresh, history=history, tools=tools, status=409)
                self.assertEqual(self.calls.call_count, 1)
                transcript = [*history, user(fresh), assistant(answer)]
                self.send("continue", history=transcript, tools=tools)
                self.assertEqual((self.sid, self.history_mode), (new, "warm"))
                self.assertEqual(self.calls.call_count, 2)
                self.assertNotIn("OLD-QUESTION", json.dumps(self.native_dialog()))

    def test_tool_timeout_is_distinct_from_idle_reclaim(self):
        self.send("lookup", tools=[TOOL])
        sid = self.sid
        self.g.saved[sid].deadline = 0
        self.g.service_actions()
        self.assertEqual(self.call("sessions")["data"][0]["reason"], "tool_timeout")
        self.send("history?", sid=sid, tools=[TOOL], status=409)
        self.assertEqual(self.calls.call_count, 1)

    def test_stream_exposes_tool_only_after_index_and_receipt(self):
        publish = Handler.sse
        observed = []

        def record(handler, event, payload):
            if (
                event == "content_block_start"
                and payload["content_block"]["type"] == "tool_use"
            ):
                session = handler.server.saved[handler.session_id]
                observed.append((session.phase, session.last_request_id))
            publish(handler, event, payload)

        with patch.object(Handler, "sse", record):
            data = self.send("lookup", stream=True, tools=[TOOL])
        self.assertIn("input_json_delta", data)
        self.assertEqual(observed, [("waiting_tool", self.receipt)])
        self.assertEqual(self.calls.call_count, 1)

    def test_failed_tool_checkpoint_does_not_publish_executable_arguments(self):
        write = self.g.archive.write

        def fail(slot, phase, **options):
            if phase == "waiting_tool":
                raise Failure(503, "Interrupted checkpoint")
            write(slot, phase, **options)

        with patch.object(self.g.archive, "write", fail):
            data = self.send("lookup", stream=True, tools=[TOOL])
        self.assertIn("event: error", data)
        self.assertNotIn("input_json_delta", data)
        self.assertNotIn("tool_use", data)
        receipt = self.receipt
        (entry,) = self.call("usage?request_id=" + receipt)["recent"]
        self.assertEqual(entry["request_id"], receipt)
        self.assertEqual(entry["status"], "error")
        self.assertGreater(entry["input_tokens"], 0)
        self.assertGreater(entry["output_tokens"], 0)
        self.restart()
        self.assertEqual(self.call("sessions")["data"][0]["reason"], "tool_interrupted")
        self.assertEqual(self.calls.call_count, 1)

    def test_retired_process_restarts_without_disturbing_two_hot_chats(self):
        identities = []
        for name in ("alpha", "bravo", "delta"):
            self.send(name)
            identities.append(self.sid)
        self.assertNotIn(identities[0], self.g.saved)
        self.assertEqual(len(self.g.saved), 2)
        report = self.call("overview")
        self.assertEqual(report["history"]["archived"], 1)
        self.assertEqual(report["history"]["saved"], 3)
        reply = self.send("history?", sid=identities[0])
        self.assertEqual(text_of(reply), "alpha\nhistory?")
        self.assertEqual(self.calls.call_count, 4)

    def test_missing_cli_transcript_does_not_silently_open_a_new_conversation(self):
        self.send("original")
        sid = self.sid
        workspace = self.g.saved[sid].root
        self.stop()
        (transcript,) = (workspace / "config" / "projects").glob("*/" + sid + ".jsonl")
        transcript.rename(transcript.with_suffix(".held-for-test"))
        self.restart()
        self.send("history?", sid=sid, status=409)
        self.restart()
        self.send("retry", sid=sid, status=409)
        self.assertEqual(self.calls.call_count, 1)
        self.assertEqual(
            self.call("sessions")["data"][0]["reason"], "history_unavailable"
        )

    def test_standby_does_not_count_as_history_or_inference(self):
        self.enterContext(patch.object(resident, "available_mib", return_value=1500))
        self.g.enable_resident(digest(A))
        self.g.refill.result(timeout=20)
        self.assertEqual(self.call("sessions?view=history")["total"], 0)
        self.assertEqual(self.calls.call_count, 0)
        self.send("worker", max_tokens=4096)
        sid = self.sid
        self.restart()
        self.g.enable_resident(digest(A))
        self.g.refill.result(timeout=20)
        overview = self.call("overview")
        self.assertEqual(overview["history"]["total"], 1)
        self.assertEqual(
            sum(x["standby"] for x in overview["sessions"]), resident.TURNS
        )
        self.assertEqual(self.calls.call_count, 1)
        self.assertIn(
            "worker", text_of(self.send("history?", sid=sid, max_tokens=4096))
        )
        self.assertEqual(self.calls.call_count, 2)
