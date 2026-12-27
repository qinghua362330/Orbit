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
from gateway import Handler, start_gateway
from runtime import Failure
from schema import digest
from test_gateway import TOOL, A, assistant, result, text_of, user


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

    def test_native_cache_owner_persists_after_gateway_restart(self):
        self.g.mode = self.g.archive.mode = "live"
        self.send("native")
        sid = self.sid
        self.restart()
        self.g.mode = self.g.archive.mode = "live"
        self.assertIn("native", text_of(self.send("history?", sid=sid)))
        self.assertFalse(self.g.saved[sid].legacy_cache)
        self.assertNotIn("cache_control", self.calls.call_args.args[0])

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
