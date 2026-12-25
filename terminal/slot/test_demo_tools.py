"""The deterministic offline model only auto-selects its own test fixtures."""

import unittest

from mock_model import _reply


def choose(prompt, names, selection="auto"):
    return _reply(
        {
            "messages": [{"role": "user", "content": prompt}],
            "tools": [{"name": "mcp__slot__" + name} for name in names],
            "tool_choice": {"type": selection},
        }
    )


class DemoToolTests(unittest.TestCase):
    def test_free_text_does_not_match_automatic_tool_commands(self):
        for names in (["archive_record"], ["Read", "mcp__shop__lookup"], ["lookup"]):
            for prompt in (
                "Please explain the word lookup. Do not run any tools.",
                "batch lookup",
                "lookup batch and then write to disk",
                "slot-local-probe lookup",
            ):
                self.assertEqual(choose(prompt, names)[2], "end_turn")

    def test_demo_commands_never_pick_unrelated_or_ambiguous_tools(self):
        for names in (
            ["archive_record"],
            ["mcp__shop__lookup"],
            ["lookup", "get_order"],
            ["Read", "lookup"],
            ["mcp__slotdemo__lookup"],
        ):
            self.assertEqual(choose("lookup order 42", names)[2], "end_turn")
        self.assertEqual(choose("lookup order 42", ["lookup"])[2], "tool_use")
        self.assertEqual(choose("lookup order 42", ["lookup"], "none")[2], "end_turn")

    def test_project_skill_selects_only_the_test_fixture(self):
        prompt = "slot-local-probe lookup order 42 using mcp__slotdemo__lookup."
        names = ["Read", "Bash", "mcp__slotdemo__lookup", "mcp__shop__lookup"]
        block, _, stop = choose(prompt, names)
        self.assertEqual(stop, "tool_use")
        self.assertEqual(block["name"], "mcp__slot__mcp__slotdemo__lookup")
        self.assertEqual(choose(prompt, ["Read", "lookup"])[2], "end_turn")
