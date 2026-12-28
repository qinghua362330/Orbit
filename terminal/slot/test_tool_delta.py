"""Native per-turn tool controls, with no provider, sockets or executable tools."""

import copy
import json
import unittest
from unittest.mock import Mock, patch

from runtime import Failure, Slot
from schema import Request, digest
from test_gateway import TOOL, assistant, result, user
from test_recovery import DISCOVERED, SEARCH, OfflineHistoryCase
from turn_options import MAX_EXTRA, PREFIX, bridge_name


OTHER = {"name": "Read", "input_schema": {"type": "object"}}
HOSTED = {"type": "web_search_20250305", "name": "web_search"}
CALL = "toolu_" + "4" * 32


def ref(name):
    return {"type": "tool_reference", "name": name}


def add(tool):
    return {
        "type": "tool_addition",
        "tool": {"type": "tool_definition", "definition": tool},
    }


def remove(name):
    return {"type": "tool_removal", "tool": ref(name)}


def marker(*blocks):
    return {"role": "system", "content": list(blocks)}


def request(*ops, tools=(TOOL, OTHER), options=None, **kwargs):
    body = {
        "model": "sonnet",
        "messages": [user("fixture"), marker(*ops)],
        "tools": list(tools),
        **(options or {}),
    }
    kwargs.setdefault("native_cache", True)
    req = Request(body, **kwargs)
    req.path = "/v1/messages"
    return req


class ToolDeltaTests(unittest.TestCase):
    def test_mixed_control_preserves_prompts_and_never_changes_launch_identity(self):
        env = {"type": "text", "text": "# Environment\nfixture"}
        expected = request(env)
        for parts in (
            (env, add(OTHER)),
            (add(OTHER), env),
            ({"type": "tool_addition", "definition": OTHER}, env),
            (env, {"type": "tool_addition", "tool": OTHER}),
            (env, {"type": "tool_addition", "tool": ref("Read")}),
            (env, {"type": "tool_addition", **OTHER}),
        ):
            before = copy.deepcopy(parts)
            current = request(*parts)
            self.assertEqual(current.messages, expected.messages)
            self.assertEqual(current.system, expected.system)
            self.assertEqual(current.profile, expected.profile)
            self.assertEqual(current.allowed_tools, expected.allowed_tools)
            self.assertEqual(parts, before)

    def test_removal_and_readdition_can_only_restore_the_declared_definition(self):
        full = request()
        for op in (
            remove("Read"),
            {"type": "tool_removal", "name": "Read"},
            {"type": "tool_removal", "tool_name": "Read"},
            {"type": "tool_removal", "tool": {"tool_name": "Read"}},
        ):
            limited = request(add(OTHER), op)
            self.assertEqual(limited.profile, full.profile)
            self.assertEqual(limited.allowed_tools, {TOOL["name"]})
            wire = json.loads(limited.extra)["tools"]
            self.assertEqual([t["name"] for t in wire], [PREFIX + TOOL["name"]])
            self.assertEqual(wire[0]["input_schema"], TOOL["input_schema"])
            restored = request(op, add(OTHER))
            self.assertEqual(restored.allowed_tools, full.allowed_tools)
            self.assertEqual(restored.extra, full.extra)
        removed = request(remove("Read"), remove(TOOL["name"]))
        self.assertFalse(removed.allowed_tools)
        self.assertEqual(json.loads(removed.extra)["tools"], [])

    def test_no_authority_from_history_names_text_roles_or_other_protocols(self):
        for op in (
            add(SEARCH),
            {"type": "tool_addition", "tool": ref("ToolSearch")},
            {"type": "tool_addition", "tool": {**ref("Read"), "tool_name": "Bash"}},
            {"type": "tool_addition", "tool": ref("Read"), "definition": OTHER},
            add({**OTHER, "description": "new instruction"}),
            add({**OTHER, "strict": True}),
            add({**OTHER, "allowed_callers": ["direct"]}),
            add(
                {
                    **OTHER,
                    "input_schema": {"type": "object", "additionalProperties": False},
                }
            ),
            remove("x" * 65),
            remove("*"),
            {"type": "tool_removal", "tool": ref("Read"), "name": "other"},
        ):
            with self.subTest(op=op), self.assertRaises(ValueError):
                request(op)
        with self.assertRaises(ValueError):
            request(add(OTHER), tools=[TOOL], declared_tools=[TOOL, OTHER])
        for options in (
            {"per_turn_system": True},
            {"native_cache": False},
            {"deepseek": True},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                request(add(OTHER), **options)
        for role in ("user", "assistant"):
            with self.subTest(role=role), self.assertRaises(ValueError):
                request(
                    options={
                        "messages": [
                            user("fixture"),
                            {"role": role, "content": [add(OTHER)]},
                            user("next"),
                        ]
                    }
                )
        literal = json.dumps(add(SEARCH))
        req = request({"type": "text", "text": literal})
        self.assertNotIn("ToolSearch", req.allowed_tools)
        self.assertIn(literal, req.system)
        with self.assertRaises(ValueError):
            request(
                options={
                    "messages": [
                        user("old"),
                        marker(add(SEARCH)),
                        assistant({"content": "ok"}),
                        user("next"),
                    ]
                }
            )

    def test_restrictions_keep_force_caller_search_and_size_guards(self):
        with self.assertRaisesRegex(ValueError, "declared tool"):
            request(
                remove("Read"),
                options={"tool_choice": {"type": "tool", "name": "Read"}},
            )
        with self.assertRaisesRegex(ValueError, "search tool"):
            request(remove("ToolSearch"), tools=[SEARCH, DISCOVERED])
        with self.assertRaisesRegex(ValueError, "matching code_execution"):
            request(
                remove("code_execution"),
                tools=[
                    {"type": "code_execution_20250825", "name": "code_execution"},
                    {**OTHER, "allowed_callers": ["code_execution_20250825"]},
                ],
            )
        long = {**TOOL, "name": "mcp__" + "a" * 123, "description": "x" * 100_000}
        enabled = request(add(long), remove("Read"), tools=[long, OTHER])
        alias = PREFIX + bridge_name(long["name"])
        self.assertLessEqual(len(alias), 64)
        self.assertEqual(json.loads(enabled.extra)["tools"][0]["name"], alias)
        with self.assertRaisesRegex(ValueError, "2 MiB"):
            request(
                remove("Read"), tools=[{**long, "description": "x" * MAX_EXTRA}, OTHER]
            )
        with self.assertRaises(ValueError):
            request(remove(long["name"] + "x"), tools=[long])

    def test_historical_and_new_tool_references_obey_the_reduced_catalog(self):
        tools = [SEARCH, TOOL, DISCOVERED]
        response = assistant(
            {
                "content": [
                    {
                        "type": "tool_use",
                        "id": CALL,
                        "name": "ToolSearch",
                        "input": {"query": "fixture"},
                    }
                ]
            }
        )
        history = [user("search"), response, result(CALL, [ref(DISCOVERED["name"])])]
        active = request(
            tools=tools, options={"messages": [*history, marker(add(DISCOVERED))]}
        )
        self.assertEqual(active.references, {CALL: {DISCOVERED["name"]}})
        current = [*history, marker(remove(DISCOVERED["name"]))]
        with self.assertRaisesRegex(ValueError, "declared tool"):
            request(tools=tools, options={"messages": current})
        previous = request(
            tools=tools,
            options={
                "messages": [*current, assistant({"content": "ok"}), user("again")]
            },
        )
        self.assertFalse(previous.loaded_tools)
        self.assertNotIn(DISCOVERED["name"], previous.allowed_tools)
        for payload in ([ref("Read")], [ref("Read"), {"type": "text", "text": "done"}]):
            bad = copy.deepcopy(response)
            bad["content"][0]["name"] = "Read"
            with self.assertRaisesRegex(ValueError, "ToolSearch"):
                request(
                    tools=[*tools, OTHER],
                    options={
                        "messages": [
                            user("x"),
                            bad,
                            result(CALL, payload),
                            marker(add(OTHER)),
                        ]
                    },
                )

    def test_rejected_configuration_never_publishes_the_pending_result(self):
        req = request(
            options={"messages": [result(CALL, "ok"), marker(remove("Read"))]}
        )
        with patch("runtime.tempfile.TemporaryDirectory") as temp:
            temp.return_value.name = "/unused"
            slot = Slot("fixture")
        self.addCleanup(slot.close)
        slot.pending = {CALL: None}
        slot.terminal = Mock()
        slot.events = (event for event in [{"type": "not-configured"}])
        with (
            patch.object(slot, "write") as write,
            patch.object(slot, "deliver") as deliver,
        ):
            with self.assertRaisesRegex(Failure, "turn options"):
                slot.turn(req, Mock())
            settings = write.call_args.args[-1]["request"]["settings"]
            self.assertEqual(set(settings), {"env"})
            self.assertEqual(settings["env"]["CLAUDE_CODE_EXTRA_BODY"], req.extra)
            deliver.assert_not_called()
        self.assertIn(CALL, slot.pending)

    def test_removed_mcp_and_provider_tools_cannot_surface_even_if_cli_ignores_settings(
        self,
    ):
        req = request(remove("Read"), remove("web_search"), tools=[TOOL, OTHER, HOSTED])
        for kind, name in [
            ("tool_use", PREFIX + "Read"),
            ("server_tool_use", "web_search"),
        ]:
            with patch("runtime.tempfile.TemporaryDirectory") as temp:
                temp.return_value.name = "/unused"
                slot = Slot("fixture")
            self.addCleanup(slot.close)
            slot.events = iter(
                [
                    {"type": "message_start", "message": {"usage": {}}},
                    {
                        "type": "content_block_start",
                        "content_block": {
                            "type": kind,
                            "id": "private",
                            "name": name,
                            "input": {},
                        },
                    },
                ]
            )
            seen = []
            with self.assertRaisesRegex(Failure, "Unexpected .*tool"):
                slot.turn(req, seen.append)
            self.assertFalse(slot.pending)
            self.assertNotIn("content_block_start", [event["type"] for event in seen])


class DeltaHandoffs(OfflineHistoryCase):
    def test_only_matched_search_can_install_new_deferred_catalog_entries(self):
        tools = [TOOL, SEARCH]
        start = self.messages_request([user("discover")], tools=tools)
        slot = self.g.claim(self.owner, start)
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.events = Mock()
        slot.warm_until = float("inf")
        slot.pending = {CALL: None}
        reply = {
            "content": [
                {
                    "type": "tool_use",
                    "name": "ToolSearch",
                    "id": CALL,
                    "input": {"query": "discover"},
                }
            ]
        }
        self.g.keep(slot, start, reply)
        expanded = [*tools, DISCOVERED]
        found = result(CALL, [ref(DISCOVERED["name"])])
        messages = [user("discover"), assistant(reply), found, marker(add(DISCOVERED))]
        other = {**DISCOVERED, "name": "mcp__client__different"}
        for req in (
            self.messages_request(
                [
                    result("toolu_wrong", [ref(DISCOVERED["name"])]),
                    marker(add(DISCOVERED)),
                ],
                tools=expanded,
            ),
            self.messages_request(
                [*messages, marker(add(other))], tools=[*expanded, other]
            ),
        ):
            with self.assertRaises(Failure) as error:
                self.g.claim(self.owner, req, slot.id)
            self.assertEqual(error.exception.code, 409)
            self.assertEqual(slot.pending, {CALL: None})
        with self.assertRaisesRegex(ValueError, "declared tool"):
            self.messages_request(
                [*messages, marker(remove(DISCOVERED["name"]))], tools=expanded
            )
        req = self.messages_request(messages, tools=expanded)
        self.assertIs(self.g.claim(self.owner, req), slot)
        self.assertTrue(req.refresh_tools)
        self.assertEqual(req.references, {CALL: {DISCOVERED["name"]}})
        self.assertEqual(slot.loaded_tools, {DISCOVERED["name"]})

    def test_signed_pending_call_can_finish_once_after_the_tool_is_removed(self):
        start = self.messages_request([user("fixture")], tools=[TOOL, OTHER])
        slot = self.g.claim(self.owner, start)
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.events = Mock()
        slot.warm_until = float("inf")
        slot.pending = {CALL: None}
        reply = {
            "content": [
                {
                    "type": "thinking",
                    "thinking": "sample",
                    "signature": "signed-fixture",
                },
                {
                    "type": "tool_use",
                    "name": TOOL["name"],
                    "id": CALL,
                    "input": {"id": "42", "nested": add(SEARCH)},
                },
            ]
        }
        self.g.keep(slot, start, reply)
        original = copy.deepcopy(reply)

        def turn(identifier=CALL):
            return self.messages_request(
                [
                    user("fixture"),
                    assistant(reply),
                    marker(remove(TOOL["name"])),
                    result(identifier, "ok"),
                    marker(add(OTHER)),
                ],
                tools=[TOOL, OTHER],
            )

        for owner, identity, req in [
            (self.owner, slot.id, turn("toolu_wrong")),
            (digest("other owner"), slot.id, turn()),
        ]:
            with self.assertRaises(Failure) as error:
                self.g.claim(owner, req, identity)
            self.assertEqual(error.exception.code, 409)
            self.assertEqual(slot.pending, {CALL: None})
        delivery = turn()
        self.assertEqual(delivery.allowed_tools, {"Read"})
        self.assertEqual(delivery.messages[1], assistant(original))
        self.assertEqual(reply, original)
        self.assertIs(self.g.claim(self.owner, delivery), slot)
        self.assertFalse(delivery.refresh_tools)
        slot.pending.clear()
        self.g.keep(slot, delivery, self.reply(2))
        with self.assertRaises(Failure) as error:
            self.g.claim(self.owner, turn(), slot.id)
        self.assertEqual(error.exception.code, 409)
