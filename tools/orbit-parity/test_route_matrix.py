"""Checks fail on removed aliases and changed handlers even if the total is unchanged."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from route_matrix import SIDEBAR, compare, panel_routes  # noqa: E402


def manifest(**overrides):
    row = dict(
        method="POST",
        path="/v1/messages",
        aliases=["/messages"],
        status="gated",
        group="inference",
    )
    row.update(overrides)
    return {"core": json.dumps(dict(schema=1, routes=[row])).encode()}


class RouteGuardTests(unittest.TestCase):
    def test_accept_new_method_without_hiding_existing_alias(self):
        current = {**manifest(), "extension": manifest(method="GET")["core"]}
        report = compare(manifest(), current)
        self.assertEqual(report["unchanged"], 2)
        self.assertEqual(report["additions"], ["GET /messages", "GET /v1/messages"])

    def test_reject_missing_swapped_or_changed_entries(self):
        for change in [
            dict(aliases=[]),
            dict(aliases=["/other"]),
            dict(method="PUT"),
            dict(path="/messages", aliases=["/v1/messages"]),
            dict(status="ported"),
            dict(group="panel"),
        ]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare(manifest(), manifest(**change))

    def test_navigation_branding_preserves_paths_and_items(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pages = {
                "page.tsx": b"createFileRoute('/vm')",
                SIDEBAR: b"name: 'vm2api', path: '/vm'",
            }
            nav = root / SIDEBAR
            nav.parent.mkdir(parents=True)
            nav.write_bytes(b"name: 'Orbit', path: '/vm'")
            page = root / "page.tsx"
            page.write_bytes(pages["page.tsx"] + b"({ component: Orbit })")
            self.assertEqual(panel_routes(pages, root)["file_routes"], ["/vm"])
            page.write_bytes(b"createFileRoute('/missing')")
            with self.assertRaisesRegex(ValueError, "Unexpected page path"):
                panel_routes(pages, root)
            page.write_bytes(pages["page.tsx"])
            nav.write_bytes(b"name: 'Orbit'")
            with self.assertRaisesRegex(ValueError, "navigation changed"):
                panel_routes(pages, root)

    def test_reject_duplicate_alias_in_extension(self):
        current = {**manifest(), "extra": manifest(path="/new")["core"]}
        with self.assertRaisesRegex(ValueError, "registered twice"):
            compare(manifest(), current)


if __name__ == "__main__":
    unittest.main()
