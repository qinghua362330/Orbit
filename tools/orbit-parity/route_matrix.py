"""Compare every public vm2api route declaration with Orbit, without network or Cargo."""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from ws_fixture import COMMIT  # noqa: E402

ROOT = HERE.parents[1]
BASE = Path("contracts/routes.json")
EXTENSIONS = Path("contracts/extensions")


SIDEBAR = "web/src/components/layout/data/sidebar-data.ts"
PANEL = ("web/src/config/nav.ts", "web/src/extensions/registry.ts", SIDEBAR)
FILE_ROUTE = re.compile(rb"""createFileRoute\(\s*['"]([^'"]+)['"]\s*\)""")


def export(repo: Path, *paths: str) -> dict[str, bytes]:
    def git(*args: str) -> bytes:
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(repo), *args],
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )

    files = git("ls-tree", "-r", "-z", "--name-only", COMMIT, "--", *paths)
    return {
        name: git("show", f"{COMMIT}:{name}")
        for name in files.decode().split(chr(0))
        if name.endswith((".json", ".ts", ".tsx"))
    }


def panel_routes(original: dict[str, bytes], root=ROOT) -> dict:
    changes = []
    routes = []
    for name, body in original.items():
        actual = (root / name).read_bytes()
        if name in PANEL:
            expected = (
                body.replace(b"name: 'vm2api'", b"name: 'Orbit'", 1)
                if name == SIDEBAR
                else body
            )
            if expected != actual:
                raise ValueError(f"Upstream navigation changed: {name}")
            continue
        if body != actual:
            changes.append(name)
        if name.endswith("/__root.tsx"):
            if body != actual:
                raise ValueError("Root route changed")
            continue
        route = FILE_ROUTE.findall(body)
        if len(route) != 1 or FILE_ROUTE.findall(actual) != route:
            raise ValueError(f"Unexpected page path: {name}")
        routes.append(route[0].decode())
    return {
        "file_routes": sorted(routes),
        "changed_page_files": sorted(changes),
        "navigation_checked": sorted(set(original) & set(PANEL)),
    }


def orbit_manifests() -> dict[str, bytes]:
    paths = [ROOT / BASE, *sorted((ROOT / EXTENSIONS).glob("*.json"))]
    return {p.relative_to(ROOT).as_posix(): p.read_bytes() for p in paths}


def inventory(manifests: dict[str, bytes]) -> dict:
    routes = {}
    for name, body in manifests.items():
        doc = json.loads(body)
        if doc.get("schema") != 1 or not doc["routes"]:
            raise ValueError(f"Unexpected route manifest {name}")
        for row in doc["routes"]:
            for path in [row["path"], *row.get("aliases", [])]:
                key = f"{row['method']} {path}"
                if key in routes:
                    raise ValueError(f"Route or alias registered twice: {key}")
                routes[key] = {
                    "primary": row["path"],
                    "group": row["group"],
                    "status": row["status"],
                }
    return routes


def compare(baseline: dict[str, bytes], current: dict[str, bytes]) -> dict:
    old, new = inventory(baseline), inventory(current)
    changed = sorted(k for k in old.keys() & new.keys() if old[k] != new[k])
    if old.keys() - new.keys() or changed:
        raise ValueError(
            f"Missing methods or paths: {sorted(old.keys() - new.keys())}. "
            f"Reassigned routes, groups or gates: {changed}"
        )

    def stats(rows: dict) -> dict:
        primary = Counter(
            v["group"]
            for key, v in rows.items()
            if key.split(" ", 1)[1] == v["primary"]
        )
        return {
            "primary": sum(primary.values()),
            "aliases": len(rows) - sum(primary.values()),
            "by_group": dict(sorted(primary.items())),
        }

    return {
        "upstream": COMMIT,
        "scope": "declared routes only",
        "baseline": stats(old),
        "orbit": stats(new),
        "unchanged": len(old),
        "additions": sorted(new.keys() - old.keys()),
        "identical_manifests": sorted(
            k for k in baseline if baseline[k] == current.get(k)
        ),
        "orbit_sha256": {k: hashlib.sha256(v).hexdigest() for k, v in current.items()},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, default=ROOT)
    args = parser.parse_args()
    original = export(args.upstream, str(BASE), str(EXTENSIONS))
    if (
        str(BASE) not in original
        or "contracts/extensions/codex-batch.json" not in original
    ):
        raise SystemExit("Incomplete upstream route fixture")
    report = compare(original, orbit_manifests())
    panel = export(args.upstream, *PANEL, "web/src/routes")
    if not set(PANEL).issubset(panel) or "web/src/routes/__root.tsx" not in panel:
        raise SystemExit("Incomplete upstream navigation fixture")
    report["panel"] = panel_routes(panel)
    if report["unchanged"] != 652 or len(report["panel"]["file_routes"]) != 36:
        raise SystemExit("Unexpected upstream baseline size")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
