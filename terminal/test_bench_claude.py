"""Local-only benchmark checks. No CLI executable, login, files or upstream."""

import contextlib
import http.client
import io
import json
import os
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import bench_claude as bench

PRIVATE = "offline-marker-never-print"
PROMPTS = [
    ("Remember synthetic tag QA123. Reply only OK. No tools.", "OK"),
    ("Reply with the tag. No tools.", "QA123"),
    ("Again, just the tag. No tools.", "QA123"),
]
REMOTE = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"


def payload(text=PROMPTS[0][0]):
    return {
        "model": bench.MODEL,
        "stream": True,
        "max_tokens": 512,
        "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}],
    }


def frame(event, eol=b"\r\n"):
    encoded = json.dumps(event, ensure_ascii=False).encode()
    return b"event: " + event["type"].encode() + eol + b"data: " + encoded + eol * 2


def delta(kind, value):
    return {
        "type": "content_block_delta",
        "delta": {"type": kind + "_delta", kind: value},
    }


def post(port, token, sid, doc, *, path="/v1/messages?beta=true", duplicate=False):
    raw = json.dumps(doc).encode()
    with contextlib.closing(
        http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    ) as conn:
        conn.putrequest("POST", path)
        conn.putheader("Content-Length", str(len(raw)))
        conn.putheader("Content-Type", "application/json")
        conn.putheader("x-api-key", token)
        conn.putheader("x-claude-code-session-id", sid)
        if duplicate:
            conn.putheader("X-Claude-Code-Session-ID", OTHER)
        conn.endheaders(raw)
        with conn.getresponse() as response:
            try:
                data = response.read()
            except http.client.IncompleteRead as exc:
                # A faulty CLI can still report result after a truncated SSE.
                # The benchmark must reject that turn independently.
                data = exc.partial
            return response.status, response.getheader("x-should-retry"), data


class Replay:
    """Return deterministic synthetic frames to the real loopback handler."""

    def __init__(self, fault=None):
        self.fault = fault
        self.closed = False
        self.connects = 0
        self.calls = []

    def preconnect(self):
        self.connects += 1
        return {"dns_ms": 100, "tcp_ms": 200, "tls_ms": 300, "reused_tls": False}

    def close(self):
        self.closed = True

    def stream(self, raw, headers, on_headers, on_chunk, *, compress, query):
        n = len(self.calls)
        self.calls.append((json.loads(raw), compress, query))
        if self.fault == "upstream":
            raise RuntimeError(PRIVATE)
        fields = {
            "content-type": "text/event-stream",
            "x-request-id": f"req_{n + 1:032x}",
            "x-orbit-history": "new" if not n else "warm",
            "x-session-id": OTHER if n and self.fault == "remote" else REMOTE,
        }
        if self.fault == "missing":
            del fields["x-session-id"]
        status = self.fault if type(self.fault) is int else 200
        on_headers(status, fields)
        if status == 200:
            events = [
                {"type": "message_start"},
                delta("thinking", "离线" + PRIVATE),
                delta("text", PROMPTS[n][1]),
            ]
            if self.fault != "truncated":
                events.append({"type": "message_stop"})
            wire = b"".join(frame(e) for e in events)
            split = wire.index("离".encode()) + 1
            for part in (wire[:split], wire[split:-1], wire[-1:]):
                on_chunk(part)
            if self.fault == "after_stop":
                raise RuntimeError(PRIVATE)
        return {
            "status": status,
            "client_headers_ms": 130,
            "flushed_ms": 10,
            "server": {"orbit-ingress": 75, "orbit-worker": 54, "orbit-queue": 7},
            "edge": {"request_ms": 103, "upstream_ms": 80},
        }


class LocalCLI:
    """Popen stand-in. Real streaming stdin writes and a real stdout pipe."""

    def __init__(self, args, *, env, fault=None, **kwargs):
        self.port = int(env["ANTHROPIC_BASE_URL"].split(":")[-1])
        self.token = env["ANTHROPIC_API_KEY"]
        self.session = args[args.index("--session-id") + 1]
        self.fault = fault
        self.messages = []
        read, write = os.pipe()
        self.stdout = os.fdopen(read, "rb")
        self.output = os.fdopen(write, "wb")
        self.stdin = self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.output.close()
        self.stdout.close()

    def wait(self, _):
        return 0

    def close(self):
        self.output.close()

    def flush(self):
        self.output.flush()

    def write(self, raw):
        doc = payload()
        self.messages.append(json.loads(raw)["message"])
        doc["messages"] = self.messages
        status, _, data = post(self.port, self.token, self.session, doc)
        answer = ""
        for line in data.splitlines():
            if line.startswith(b"data: "):
                event = json.loads(line[6:])
                answer += event.get("delta", {}).get("text", "")
                self.emit("stream_event", event=event)
        self.messages.append({"role": "assistant", "content": answer})
        self.emit(
            "result",
            is_error=status != 200,
            result=answer if status == 200 else PRIVATE,
        )
        return len(raw)

    def emit(self, kind, **body):
        event = dict(
            type=kind, session_id=OTHER if self.fault == kind else self.session, **body
        )
        if self.fault == "missing_result_session" and kind == "result":
            del event["session_id"]
        self.output.write(json.dumps(event, ensure_ascii=False).encode() + b"\n")


def trial(transport, *, turns=3, optimize=True):
    with (
        patch.object(bench, "conversation", return_value=PROMPTS),
        patch.object(
            bench.tempfile,
            "TemporaryDirectory",
            return_value=contextlib.nullcontext("/fixture"),
        ),
        patch.object(
            bench.subprocess,
            "Popen",
            side_effect=lambda *a, **kw: LocalCLI(*a, **kw, fault=transport.fault),
        ),
    ):
        return bench.measure(transport, "/fixture/cli", turns=turns, optimize=optimize)


class BenchTests(unittest.TestCase):
    def test_arbitrary_utf8_crlf_splits_thinking_and_first_visible_text(self):
        row = {}
        frames = bench.Frames(row)
        pieces = [
            b": keepalive\n\n" + frame({"type": "message_start"}),
            frame(delta("thinking", "隐藏" + PRIVATE), b"\n"),
            frame(delta("text", " \t")),
            frame(delta("text", "首字")),
            frame(delta("text", "下一句")) + frame({"type": "message_stop"}),
        ]
        for when, piece in enumerate(pieces):
            for char in piece:
                frames.feed(bytes([char]), when)
        self.assertEqual(
            row,
            {
                "wire_event_ms": 0,
                "wire_thinking_ms": 1,
                "wire_text_ms": 3,
                "wire_stop_ms": 4,
            },
        )
        self.assertFalse(frames.pending)

    def test_reject_tool_blocks_upstream_errors_and_oversized_input(self):
        for event in (
            {
                "type": "content_block_start",
                "content_block": {"type": "tool_use", "name": PRIVATE},
            },
            {
                "type": "content_block_start",
                "content_block": {"type": "server_tool_use"},
            },
            {"type": "error", "error": {"message": PRIVATE}},
        ):
            with self.assertRaises(RuntimeError) as failure:
                bench.Frames({}).feed(frame(event), 1)
            self.assertNotIn(PRIVATE, str(failure.exception))
        for size in (bench.MAX_FRAME, bench.MAX_REPLY):
            with self.assertRaises(RuntimeError):
                bench.Frames({}).feed(b"x" * (size + 1), 2)

    def test_no_private_environment_tools_retries_or_persistent_cli_history(self):
        with (
            bench.Probe(Replay(), bench.MODEL, PROMPTS, True) as probe,
            patch.dict(
                os.environ, {"ANTHROPIC_API_KEY": PRIVATE, "HTTPS_PROXY": PRIVATE}
            ),
        ):
            args, env = bench.client_command("/fixture/cli", Path("/fixture"), probe)
            self.assertNotIn(PRIVATE, str((env, args)))
            self.assertEqual(env["ANTHROPIC_API_KEY"], probe.local_token)
            self.assertEqual(
                env["ANTHROPIC_BASE_URL"], f"http://127.0.0.1:{probe.server_port}"
            )
            self.assertEqual(env["CLAUDE_CODE_MAX_RETRIES"], "0")
            self.assertEqual(env["HOME"], "/fixture")
            self.assertEqual(args[args.index("--tools") + 1], "")
            for flag in (
                "--restricted",
                "--strict-mcp-config",
                "--disable-slash-commands",
                "--no-session-persistence",
            ):
                self.assertIn(flag, args)
            self.assertTrue(
                json.loads(args[args.index("--settings") + 1])["disableAllHooks"]
            )
            self.assertNotIn("--resume", args)

    def test_only_synthetic_input_once_and_never_replay(self):
        transport = Replay()
        with bench.Probe(transport, bench.MODEL, PROMPTS, False) as probe:
            thread = threading.Thread(
                target=probe.serve_forever, args=(0.01,), daemon=True
            )
            thread.start()
            try:
                turn = bench.Turn(0)
                turn.started = bench.perf_counter_ns()
                probe.active = turn
                args = (probe.server_port, probe.local_token, probe.session)
                bad = payload()
                bad["messages"][0]["content"].append({"type": "text", "text": PRIVATE})
                docs = [
                    payload(PRIVATE),
                    payload(PROMPTS[0][0] + PRIVATE),
                    bad,
                    payload() | {"tools": [{"name": "Bash"}]},
                    payload() | {"mcp_servers": [{"url": PRIVATE}]},
                    payload() | {"container": PRIVATE},
                    payload() | {"model": "other"},
                    payload() | {"stream": False},
                    payload() | {"max_tokens": 513},
                    payload() | {"system": probe.local_token},
                ]
                denied = (400, "false", b"")
                for doc in docs:
                    self.assertEqual(post(*args, doc), denied)
                self.assertEqual(post(*args, payload(), duplicate=True), denied)
                self.assertEqual(
                    post(*args, payload(), path="/v1/messages?other=1"), denied
                )
                self.assertEqual(
                    post(probe.server_port, PRIVATE, probe.session, payload()), denied
                )
                self.assertEqual(
                    post(probe.server_port, probe.local_token, OTHER, payload()), denied
                )
                self.assertFalse(transport.calls)
                self.assertEqual(post(*args, payload())[0], 200)
                self.assertEqual(post(*args, payload()), denied)
                self.assertEqual(len(transport.calls), 1)
            finally:
                probe.shutdown()
                thread.join(2)

    def test_history_matches_every_prior_answer_and_keeps_native_blocks(self):
        with patch.object(
            bench.http.server.ThreadingHTTPServer, "__init__", return_value=None
        ):
            probe = bench.Probe(Replay(), bench.MODEL, PROMPTS, False)
        doc = payload()
        doc["system"] = [
            {
                "type": "text",
                "text": "CLI instructions",
                "cache_control": {"type": "ephemeral"},
            }
        ]
        previous = [
            {"type": "thinking", "thinking": "fixture", "signature": "sig"},
            {"type": "redacted_thinking", "data": "fixture"},
            {"type": "reasoning", "reasoning": "fixture"},
            {"type": "text", "text": " O"},
            {"type": "text", "text": "K\n"},
        ]
        doc["messages"].extend(
            [
                {"role": "assistant", "content": previous},
                {"role": "user", "content": PROMPTS[1][0]},
                {"role": "assistant", "content": f" {PROMPTS[1][1]}\n"},
                {"role": "user", "content": PROMPTS[2][0]},
            ]
        )
        good = json.dumps(doc)
        probe.active = bench.Turn(2)
        for index, value in (
            (1, {"role": "system", "content": "OK"}),
            (1, {"role": "assistant", "content": PRIVATE}),
            (
                1,
                {
                    "role": "assistant",
                    "content": previous + [{"type": "text", "text": PRIVATE}],
                },
            ),
            (1, {"role": "assistant", "content": previous + [{"type": "tool_use"}]}),
            (3, {"role": "assistant", "content": "OK"}),
            (4, {"role": "user", "content": PROMPTS[2][0] + " "}),
        ):
            bad = json.loads(good)
            bad["messages"][index] = value
            with self.assertRaises(RuntimeError):
                probe.reserve(json.dumps(bad).encode(), probe.session)
        extra = json.loads(good)
        extra["messages"].insert(0, {"role": "system", "content": PRIVATE})
        for bad in (extra, doc | {"system": [{"type": "tool_use"}]}):
            with self.assertRaises(RuntimeError):
                probe.reserve(json.dumps(bad).encode(), probe.session)
        self.assertFalse(probe.active.sent)
        for system in (doc["system"], "CLI instructions"):
            probe.active = bench.Turn(2)
            raw = json.dumps(doc | {"system": system}).encode()
            self.assertTrue(probe.reserve(raw, probe.session).sent)

    def test_cli_effort_marker_is_stable_and_never_replaces_user_history(self):
        with patch.object(
            bench.http.server.ThreadingHTTPServer, "__init__", return_value=None
        ):
            probe = bench.Probe(Replay(), bench.MODEL, PROMPTS, True)
        marker = {
            "role": "system",
            "content": [
                {
                    "type": "text",
                    "text": "CLI context",
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "output_config": {"effort": "medium"},
        }
        doc = payload()
        doc["messages"].append(marker)
        probe.active = bench.Turn(0)
        self.assertTrue(probe.reserve(json.dumps(doc).encode(), probe.session).sent)
        doc["messages"] += [
            {"role": "assistant", "content": "OK"},
            {"role": "user", "content": PROMPTS[1][0]},
        ]
        probe.active = bench.Turn(1)
        for invalid in (
            {"content": PRIVATE},
            {"output_config": {"effort": "high"}},
            {"content": [{"type": "tool_use"}]},
        ):
            changed = json.loads(json.dumps(doc))
            changed["messages"][1].update(invalid)
            with self.assertRaises(RuntimeError):
                probe.reserve(json.dumps(changed).encode(), probe.session)
        marker["content"] = "CLI context"
        self.assertTrue(probe.reserve(json.dumps(doc).encode(), probe.session).sent)

    def test_replay_three_turns_same_session_disjoint_timings_and_no_body(self):
        for optimize in (True, False):
            transport = Replay()
            turns = trial(transport, optimize=optimize)
            self.assertTrue(transport.closed)
            self.assertEqual(transport.connects, int(optimize))
            self.assertEqual(len(transport.calls), 3)
            self.assertEqual(len({turn.receipt for turn in turns}), 3)
            for index, turn in enumerate(turns):
                row = turn.stats
                doc, compress, query = transport.calls[index]
                self.assertEqual(compress, optimize)
                self.assertEqual(query, "beta=true")
                self.assertEqual(len(doc["messages"]), 2 * index + 1)
                self.assertTrue(row["same_session"])
                self.assertEqual(row["history"], "warm" if index else "new")
                self.assertEqual("preconnect" in row, optimize and not index)
                self.assertEqual(row["outside_gateway_to_headers_ms"], 55)
                self.assertEqual(row["edge_before_upstream_ms"], 23)
                self.assertEqual(row["outside_edge_ms"], 27)
                self.assertEqual(
                    row["cli_delivery_ms"],
                    round(row["client_text_ms"] - row["wire_text_ms"], 3),
                )
                self.assertLessEqual(row["transport_start_ms"], row["wire_text_ms"])
                self.assertLessEqual(row["wire_text_ms"], row["client_text_ms"])
                for secret in (PRIVATE, REMOTE, turn.receipt, PROMPTS[0][0], "QA123"):
                    self.assertNotIn(secret, json.dumps(row))

    def test_failed_turns_never_retry_or_disclose_text(self):
        for fault in (
            307,
            409,
            502,
            "upstream",
            "missing",
            "remote",
            "truncated",
            "after_stop",
            "stream_event",
            "result",
            "missing_result_session",
        ):
            transport = Replay(fault)
            output = io.StringIO()
            with self.subTest(fault=fault):
                with (
                    contextlib.redirect_stdout(output),
                    contextlib.redirect_stderr(output),
                    self.assertRaises(RuntimeError) as failure,
                ):
                    trial(transport)
                self.assertTrue(transport.closed)
                self.assertEqual(len(transport.calls), 2 if fault == "remote" else 1)
                for secret in (PRIVATE, REMOTE, PROMPTS[0][0]):
                    self.assertNotIn(secret, str(failure.exception) + output.getvalue())

    def test_legacy_gateway_partial_clocks_do_not_invent_a_network_duration(self):
        row = {
            "transport": {
                "client_headers_ms": 1200,
                "server": {"orbit-worker": 900, "orbit-queue": 50},
                "edge": {"connect_ms": 2, "upstream_ms": 1000},
            }
        }
        bench.summarize(row)
        self.assertNotIn("outside_gateway_to_headers_ms", row)
        self.assertNotIn("edge_before_upstream_ms", row)
        self.assertNotIn("outside_edge_ms", row)

    def test_reversed_timings_are_omitted_independently_of_real_zeroes(self):
        row = {
            "client_text_ms": 150,
            "wire_text_ms": 151,
            "transport": {
                "client_headers_ms": 123.6,
                "server": {"orbit-ingress": 124},
                "edge": {"request_ms": 124, "upstream_ms": 125},
            },
        }
        bench.summarize(row)
        self.assertEqual(set(row), {"client_text_ms", "wire_text_ms", "transport"})
        self.assertEqual(row["transport"]["edge"]["upstream_ms"], 125)
        row["wire_text_ms"] = 150
        row["transport"]["client_headers_ms"] = 124
        bench.summarize(row)
        self.assertEqual(row["cli_delivery_ms"], 0)
        self.assertEqual(row["outside_gateway_to_headers_ms"], 0)
        self.assertEqual(row["outside_edge_ms"], 0)
        self.assertNotIn("edge_before_upstream_ms", row)

    def test_reject_unbounded_or_non_synthetic_jobs_before_any_launch(self):
        for options in (
            {"turns": 0},
            {"turns": True},
            {"turns": 5},
            {"long": True, "turns": 3},
            {"model": "--resume"},
        ):
            with (
                patch.object(bench.subprocess, "Popen") as launch,
                self.assertRaises(RuntimeError),
            ):
                bench.measure(Replay(), "/fixture/cli", **options)
            launch.assert_not_called()
        long = bench.conversation(True)
        self.assertLess(len(json.dumps(payload(long[0][0])).encode()), bench.MAX_BODY)
        self.assertGreater(len(long[0][0]), 32 * 1024)

    def test_plain_comparison_still_rejects_unencrypted_remote_urls(self):
        key = "sk-vm-" + "0" * 64
        with (
            patch.object(
                bench.sys,
                "argv",
                ["bench_claude", "--base-url", "http://fixture.invalid", "--plain"],
            ),
            patch.object(bench, "find_cli", return_value="/fixture/cli"),
            patch.object(bench, "read_key", return_value=key),
            patch.object(bench, "measure") as launch,
            self.assertRaises(SystemExit) as exit_code,
        ):
            bench.main()
        launch.assert_not_called()
        self.assertNotIn(key, str(exit_code.exception))

    def test_main_replaces_transport_errors_without_exposing_secrets_or_retrying(self):
        out = io.StringIO()
        with (
            patch.object(
                bench.sys,
                "argv",
                ["bench_claude", "--base-url", "https://fixture.invalid"],
            ),
            patch.object(bench, "find_cli", return_value="/fixture/cli"),
            patch.object(bench, "read_key", return_value=PRIVATE),
            patch.object(
                bench, "OrbitTransport", side_effect=RuntimeError(PRIVATE)
            ) as constructor,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
            self.assertRaises(SystemExit) as exit_code,
        ):
            bench.main()
        constructor.assert_called_once()
        self.assertNotIn(PRIVATE, str(exit_code.exception) + out.getvalue())


if __name__ == "__main__":
    unittest.main()
