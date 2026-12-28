"""Reject misleading equality in the three-way synthetic protocol check."""

from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from wire_chain import model_order, normalize  # noqa: E402


class WireChecks(unittest.TestCase):
    def test_dynamic_fields_keep_cross_frame_references_and_user_arguments(self):
        def transcript(identifier, timestamp, reference, argument):
            return [
                {"id": identifier, "created": timestamp, "input": {"id": argument}},
                {"item_id": reference, "type": "done"},
            ]

        def value(*args):
            return normalize(transcript(*args), {}, False)[0]

        a = value("x", 1, "x", "42")
        self.assertEqual(a, value("y", 2, "y", "42"))
        self.assertNotEqual(a, value("x", 1, "y", "42"))
        self.assertNotEqual(a, value("x", 1, "x", "43"))

    def test_catalog_is_checked_before_comparing_the_common_fields(self):
        request = {
            "input": "hi",
            "tools": [{"type": "function", "name": "check"}],
            "tool_choice": "required",
        }
        response = {
            "object": "response",
            "id": "resp_x",
            "tools": request["tools"],
            "tool_choice": "required",
        }
        basic = {"object": "response", "id": "resp_y"}
        self.assertEqual(
            normalize(response, request, True), (normalize(basic, request, False)[0], 2)
        )
        for bad in (
            basic,
            {**response, "tools": []},
            {**response, "tool_choice": "auto"},
        ):
            with self.assertRaises(AssertionError):
                normalize(bad, request, True)

    def test_result_pairing_is_checked_even_when_the_same_values_are_present(self):
        calls = [
            {"type": "tool_use", "id": k, "input": {"id": v}}
            for k, v in [("a", "42"), ("b", "43")]
        ]
        results = [
            {"type": "tool_result", "tool_use_id": k, "content": "receipt-" + v}
            for k, v in [("b", "43"), ("a", "42")]
        ]
        message = {
            "messages": [
                {"role": "assistant", "content": calls},
                {"role": "user", "content": results},
            ]
        }
        self.assertEqual(model_order(message), ["43", "42"])
        mismatched = deepcopy(message)
        x, y = mismatched["messages"][1]["content"]
        x["content"], y["content"] = y["content"], x["content"]
        with self.assertRaises(AssertionError):
            model_order(mismatched)


if __name__ == "__main__":
    unittest.main()
