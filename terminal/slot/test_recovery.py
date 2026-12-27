"""Real, unmodified CLI and Rust PTY; all model requests terminate on loopback."""

import json
import tempfile
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import mock_model
import runtime
from demo_files import pdf
from gateway import Handler, start_gateway
from runtime import Failure
from schema import digest
from test_gateway import ALMA_BASH, TOOL, A, assistant, result, text_of, user
from test_media import IMAGE, block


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

    def call(self, path, body=None, *, sid=None, status=200):
        headers = {"Content-Type": "application/json", "x-api-key": A}
        if sid:
            headers["x-session-id"] = sid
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
                if status == 409:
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
        for text in ("one result", "other result"):
            self.assertEqual(text_of(answer).count(text), 1)
        self.call("messages", body, status=409)
        self.assertEqual(self.calls.call_count, 2)
        messages.extend([assistant(answer), user("finished")])
        self.call("messages", body)
        self.assertEqual(self.sid, slot)
        self.assertEqual(self.calls.call_count, 3)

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
        for invalid in (
            returned,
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

        def fail(slot, phase):
            if phase == "waiting_tool":
                raise Failure(503, "Interrupted checkpoint")
            write(slot, phase)

        with patch.object(self.g.archive, "write", fail):
            data = self.send("lookup", stream=True, tools=[TOOL])
        self.assertIn("event: error", data)
        self.assertNotIn("input_json_delta", data)
        self.assertNotIn("tool_use", data)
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
        self.assertEqual(sum(x["standby"] for x in overview["sessions"]), 2)
        self.assertEqual(self.calls.call_count, 1)
        self.assertIn(
            "worker", text_of(self.send("history?", sid=sid, max_tokens=4096))
        )
        self.assertEqual(self.calls.call_count, 2)
