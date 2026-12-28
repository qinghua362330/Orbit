"""Synthetic Messages requests and real, offline history reservations."""

import copy
import unittest
from unittest.mock import Mock

from runtime import Failure
from schema import Request, digest
from test_gateway import TOOL, assistant, result, user
from test_media import IMAGE, PNG
from test_recovery import OfflineHistoryCase


A, B = ("toolu_" + c * 32 for c in "ab")


def part(value):
    return {"type": "text", "text": value}


def call(key):
    return {
        "type": "tool_use",
        "id": key,
        "name": TOOL["name"],
        "input": {"id": "42"},
    }


def request(body, **flags):
    flags.setdefault("native_cache", True)
    return Request({"model": "opus", "messages": [user("start")], **body}, **flags)


class NativeToolContent(unittest.TestCase):
    def test_empty_collections_do_not_change_cli_options_or_tool_permissions(self):
        plain = request({"tools": [TOOL]})
        for servers in (None, []):
            for betas in (None, []):
                body = {"tools": [TOOL], "mcp_servers": servers, "betas": betas}
                before = copy.deepcopy(body)
                current = request(body)
                self.assertEqual(body, before)
                for key in ("extra", "prompt", "profile", "tools", "allowed_tools"):
                    self.assertEqual(getattr(current, key), getattr(plain, key))

    def test_nonempty_or_malformed_options_never_reach_the_bridge(self):
        for key in ("mcp_servers", "betas"):
            for value in (
                {},
                False,
                0,
                "",
                [None],
                ["unrecognized"],
                [
                    {
                        "url": "https://fixture.invalid/mcp",
                        "authorization_token": "synthetic",
                    }
                ],
            ):
                with (
                    self.subTest(key=key),
                    self.assertRaisesRegex(ValueError, key) as exc,
                ):
                    request({"mcp_servers": [], "betas": [], key: value})
                self.assertNotIn("synthetic", str(exc.exception))
            for flags in (
                {"native_cache": False},
                {"deepseek": True},
                {"per_turn_system": True},
                {"prepare": True},
            ):
                with self.assertRaisesRegex(ValueError, key):
                    request({key: []}, **flags)
        with self.assertRaisesRegex(ValueError, "server tool"):
            request({"tools": [{"type": "mcp_toolset", "mcp_server_name": "remote"}]})
        for kind in ("mcp_tool_use", "mcp_tool_result"):
            with self.assertRaisesRegex(ValueError, "Unsupported block"):
                request(
                    {
                        "messages": [
                            user("ask"),
                            assistant({"content": [{"type": kind}]}),
                            user("more"),
                        ]
                    }
                )

    def test_messages_uses_the_same_text_boundaries_in_mcp_and_history(self):
        for source, expected in (
            ("unchanged", "unchanged"),
            ([], ""),
            ([part("single")], "single"),
            ([part("first"), part("second")], "first\nsecond"),
            ([part("one\n"), part(""), part("三")], "one\n\n\n三"),
        ):
            with self.subTest(expected=expected):
                msg = result(A, source)
                msg["content"][0]["is_error"] = True
                before = copy.deepcopy(msg)
                req = request({"messages": [msg]})
                self.assertEqual(req.messages[0]["content"][0]["content"], expected)
                self.assertEqual(
                    req.results[A], {"content": [part(expected)], "isError": True}
                )
                self.assertEqual(msg, before)

    def test_tool_separator_does_not_change_other_protocols_or_text_fields(self):
        parts = [part("one"), part("two")]
        body = {"messages": [result(A, parts)]}
        for flags in (
            {"native_cache": False},
            {"per_turn_system": True},
            {"deepseek": True},
        ):
            req = request(body, **flags)
            self.assertEqual(req.results[A]["content"], [part("onetwo")])
        req = request({"messages": [user(parts)], "system": parts})
        self.assertEqual((req.prompt, req.system), ("onetwo", "onetwo"))
        with self.assertRaisesRegex(ValueError, "text blocks"):
            request({"messages": [result(A, [part("one"), part(None)])]})

    def test_image_order_and_bytes_survive_nested_cache_hints(self):
        policy = {"type": "ephemeral", "ttl": "5m"}
        parts = [part("before"), dict(IMAGE, cache_control=policy), part("after")]
        before = copy.deepcopy(parts)
        req = request({"messages": [result(A, parts)]})
        self.assertTrue(req.short_cache)
        self.assertEqual(
            req.messages[0]["content"][0]["content"],
            [part("before"), IMAGE, part("after")],
        )
        self.assertEqual(
            req.results[A]["content"],
            [
                part("before"),
                {"type": "image", "data": PNG, "mimeType": "image/png"},
                part("after"),
            ],
        )
        self.assertEqual(parts, before)
        for source in (
            {"type": "url", "url": "https://fixture.invalid/image.png"},
            {"type": "file", "file_id": "file_fixture"},
        ):
            with self.assertRaises(ValueError):
                request(
                    {"messages": [result(A, [{"type": "image", "source": source}])]}
                )


class NativeToolHistory(OfflineHistoryCase):
    def test_orphan_or_duplicate_images_are_rejected_before_import(self):
        for prefix in (
            [user("first"), assistant(self.reply(1))],
            [
                user("first"),
                assistant({"content": [call(A)]}),
                result(A, "already paired"),
            ],
        ):
            for parts in ([IMAGE], [part("caption"), IMAGE]):
                past = [
                    *prefix,
                    result(A, parts),
                    assistant(self.reply(2)),
                    user("next"),
                ]
                req = self.messages_request(past)
                before = copy.deepcopy(req.messages)
                with self.assertRaisesRegex(
                    ValueError, "attachment.*matching tool_use"
                ):
                    self.g.claim(self.owner, req)
                self.assertEqual(req.messages, before)
                self.assertIsNone(req.import_seed)
                self.assertFalse(req.import_history)
                self.assertFalse(self.g.running)
                self.assertFalse(self.g.saved)

    def test_matched_image_and_multiline_text_survive_import(self):
        past = [
            user("first"),
            assistant({"content": [call(A), call(B)]}),
            result(A, [part("one"), part("two")]),
            result(B, [part("caption"), IMAGE]),
            assistant(self.reply(2)),
            user("next"),
        ]
        req = self.messages_request(past, mcp_servers=[], betas=None)
        slot = self.g.claim(self.owner, req)
        self.assertTrue(req.import_history)
        self.assertFalse(req.live_results)
        first, second = req.import_seed[2]["content"]
        self.assertEqual(first["content"], "one\ntwo")
        self.assertEqual(second["content"], [part("caption"), IMAGE])
        self.g.keep(slot, req, self.reply(3))

    def test_signed_history_cannot_replay_a_tool_or_hide_changed_text_boundaries(self):
        history = [user("first")]
        req = self.messages_request(history)
        slot = self.g.claim(self.owner, req)
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.events = Mock()
        for key, content in ((A, [part("one"), part("two")]), (B, "next")):
            slot.pending = {key: None}
            reply = {"content": [self.reply(1)["content"][0], call(key)]}
            self.g.keep(slot, req, reply)
            history += [assistant(reply), result(key, content)]
            req = self.messages_request(history, mcp_servers=None, betas=[])
            if key == A:
                self.assertIs(self.g.claim(self.owner, req), slot)
                self.assertEqual(req.results[A]["content"], [part("one\ntwo")])
        for sid in (None, slot.id):
            for index, update in (
                (1, {"signature": "changed"}),
                (2, {"content": "onetwo"}),
                (3, {"signature": "changed"}),
            ):
                changed = copy.deepcopy(history)
                changed[index]["content"][0].update(update)
                with self.assertRaises(Failure) as exc:
                    self.g.claim(self.owner, self.messages_request(changed), sid)
                self.assertEqual(exc.exception.code, 409)
            with self.assertRaises(Failure):
                self.g.claim(
                    digest("another-owner"), self.messages_request(history), sid
                )
        self.assertIs(self.g.claim(self.owner, self.messages_request(history)), slot)
        for sid in (None, slot.id):
            with self.assertRaises(Failure):
                self.g.claim(self.owner, self.messages_request(history), sid)
