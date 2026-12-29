"""Local release gates. Never contact a registry, slot, browser or model."""

import ast
import hashlib
import json
import re
import shlex
import tempfile
import unittest
from pathlib import Path

from check_panel import check

DEPLOY = Path(__file__).resolve().parent
ROOT = DEPLOY.parents[1]
TERMINAL = ROOT / "terminal"
SLOT = TERMINAL / "slot"


class PanelBuildTests(unittest.TestCase):
    def setUp(self):
        self.dist = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.dist / "assets").mkdir()
        self.entry = "assets/index-Ab_cd1.js"
        self.chunk = "assets/vm~list-QJ-X9.js"
        self.assets = {
            self.entry: b"import('./vm~list-QJ-X9.js')",
            self.chunk: b"const base='/api/panel/terminal-slots'",
            "assets/index-ab.css": b":root{color:black}",
        }
        for name, data in self.assets.items():
            (self.dist / name).write_bytes(data)
        self.record = {
            "base": "/orbit",
            "platform": "linux",
            "kvm": True,
            "entries": [self.entry],
            "assets": {
                name: hashlib.sha256(data).hexdigest()
                for name, data in self.assets.items()
            },
        }
        self.emit()

    def emit(self):
        (self.dist / "index.html").write_text(
            f'<script type="module" src="{self.record["base"]}/{self.entry}"></script>'
        )
        (self.dist / "orbit-build.json").write_text(json.dumps(self.record))

    def test_kvm_docker_and_root_panels(self):
        for prefix, kvm in (("/orbit", True), ("/prefix/user", False), ("", False)):
            with self.subTest(prefix=prefix, kvm=kvm):
                self.record.update(base=prefix, kvm=kvm)
                self.emit()
                self.assertEqual(check(self.dist, prefix, kvm), 3)
                with self.assertRaises(ValueError):
                    check(self.dist, prefix, not kvm)

    def test_wrong_target_or_missing_terminal_build_is_rejected(self):
        for change in (
            {"platform": "darwin"},
            {"platform": None},
            {"kvm": 1},
            {"base": "/different"},
            {"assets": {}},
            {"entries": []},
            {"entries": ["assets/absent.js"]},
        ):
            with self.subTest(change=change):
                (self.dist / "orbit-build.json").write_text(
                    json.dumps(self.record | change)
                )
                with self.assertRaises(ValueError):
                    check(self.dist, "/orbit", True)

    def test_modified_or_missing_lazy_asset_is_not_hidden_by_valid_entry(self):
        chunk = self.dist / self.chunk
        chunk.write_bytes(self.assets[self.chunk] + b" /* stale */")
        with self.assertRaisesRegex(ValueError, "资源校验失败"):
            check(self.dist, "/orbit", True)
        chunk.rename(self.dist / "different.js")
        with self.assertRaisesRegex(ValueError, "缺失"):
            check(self.dist, "/orbit", True)

    def test_stray_script_cannot_mask_missing_api(self):
        del self.record["assets"][self.chunk]
        self.emit()
        with self.assertRaisesRegex(ValueError, "原生槽接口"):
            check(self.dist, "/orbit", True)

    def test_foreign_entry_and_path_traversal_are_rejected(self):
        (self.dist / "index.html").write_text(
            '<script type="module" src="https://example.invalid/index.js"></script>'
        )
        with self.assertRaisesRegex(ValueError, "入口"):
            check(self.dist, "/orbit", True)
        self.record["assets"]["assets/../index.html"] = "0" * 64
        self.emit()
        with self.assertRaisesRegex(ValueError, "路径"):
            check(self.dist, "/orbit", True)

    def test_receipt_cannot_use_symlinks(self):
        first = self.dist / self.entry
        other = first.rename(self.dist / "other.js")
        first.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "缺失或无效"):
            check(self.dist, "/orbit", True)


def imported_modules(path):
    for node in ast.walk(ast.parse(path.read_bytes())):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "slot":
                yield from ("slot." + alias.name for alias in node.names)
            else:
                yield node.module


class ControllerPackagingTests(unittest.TestCase):
    def test_linux_controller_dependencies_in_both_install_guides(self):
        guide = (TERMINAL / "linux/README.md").read_text()
        layout = re.search(
            r"(?m)^```text\n安装根目录/\n([^`]+?)^镜像构建目录/\n", guide
        )
        self.assertIsNotNone(layout)
        listed = {
            name
            for name in layout[1].split()
            if re.fullmatch(r"(?:slot/)?\w+\.py", name)
        }
        self.assertIn("linux_worker.py", listed)

        # Only count files copied into the controller, not the guest build context.
        copied = set()
        deploy = (DEPLOY / "README.md").read_text()
        for block in re.findall(r"(?ms)^```sh\n(.*?)^```$", deploy):
            for line in block.replace("\\\n", " ").splitlines():
                if line.startswith("cp "):
                    _, *sources, dest = shlex.split(line)
                    if dest.rstrip("/") == "$ROOT/release/terminal/slot":
                        copied.update(src.removeprefix("terminal/") for src in sources)

        for name in sorted(listed):
            with self.subTest(module=name):
                path = TERMINAL / name
                self.assertTrue(path.is_file() and not path.is_symlink(), name)
                for module in imported_modules(path):
                    # vm.py and tui.py load this only for a configured cluster.
                    if name in ("vm.py", "tui.py") and module == "cluster_engine":
                        continue
                    dependency = module.replace(".", "/") + ".py"
                    if module.startswith("slot."):
                        self.assertIn(dependency, copied)
                        self.assertIn(dependency, listed)
                    elif (TERMINAL / dependency).is_file():
                        self.assertIn(dependency, listed)


class GuestPackagingTests(unittest.TestCase):
    def assert_complete(self, modules):
        local = {path.stem for path in SLOT.glob("*.py")}
        self.assertTrue({"gateway", "admission", "official", "media"} <= modules)
        for name in sorted(modules):
            path = SLOT / (name + ".py")
            with self.subTest(module=name):
                self.assertTrue(path.is_file() and not path.is_symlink(), name)
                imports = {module.split(".")[0] for module in imported_modules(path)}
                self.assertEqual((imports & local) - modules, set(), name)

    def test_local_cluster_and_kvm_ship_the_same_guest_modules(self):
        layouts = {}
        for target in ("linux", "cluster", "kvm"):
            file = TERMINAL / target / "Dockerfile"
            # A separate COPY in the KVM runner cannot satisfy a guest import.
            lines = file.read_text().replace("\\\n", " ").splitlines()
            guest = "\n".join(
                line
                for line in lines
                if line.startswith("COPY ")
                and line.endswith(("/opt/terminal/", "/opt/orbit/"))
            )
            modules = set(re.findall(r"\bslot/(\w+)\.py\b", guest))
            self.assert_complete(modules)
            self.assertIn("slot/kin-terminal-guest", guest)
            self.assertFalse(any(name.startswith("test_") for name in modules))
            self.assertIn(
                "!slot/*.py", file.with_name("Dockerfile.dockerignore").read_text()
            )
            layouts[target] = modules
        for target in ("cluster", "kvm"):
            self.assertEqual(layouts["linux"], layouts[target], target)

    def test_mac_guest_includes_dynamic_imports_and_shared_policy_fixture(self):
        code = (TERMINAL / "vm.py").read_text()
        manifests = [
            set(ast.literal_eval(node.value))
            for node in ast.walk(ast.parse(code))
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Tuple)
            and any(isinstance(t, ast.Name) and t.id == "files" for t in node.targets)
        ]
        self.assertEqual(len(manifests), 1)
        self.assert_complete(manifests[0])
        self.assertIn('arcname="fixtures/admission-v1.json"', code)
        self.assertTrue(json.loads((SLOT / "fixtures/admission-v1.json").read_bytes()))

    def test_standalone_compose_tracks_gateway_release(self):
        compose = (DEPLOY / "compose.yaml").read_text()
        version = (ROOT / "VERSION").read_text().strip()
        self.assertIn(f"image: orbit-control:{version}\n", compose)
        self.assertIn("target: /opt/vm2api/web/dist", compose)
        self.assertGreaterEqual(compose.count("create_host_path: false"), 5)
        image = (ROOT / "Dockerfile").read_text()
        self.assertIn("VITE_TERMINAL_PLATFORM=linux", image)
        self.assertIn("deploy/check_panel.py web/dist", image)
        self.assertIn(
            "kin-kernel kin-proxy kin-egress kin-oauth-auth kin-computer", image
        )
        self.assertIn("python3-numpy", image)
        self.assertIn("tools/dubias", image)
        major = re.search(r"image: postgres:(\d+)-", compose).group(1)
        self.assertIn(f"FROM postgres:{major}-bookworm@sha256:", image)
        self.assertIn("for tool in pg_dump pg_restore", image)
        self.assertIn(f"PostgreSQL) {major}", image)


if __name__ == "__main__":
    unittest.main()
