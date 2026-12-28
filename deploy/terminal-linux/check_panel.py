"""Verify the static Orbit panel before switching a release. No HTTP or credentials."""

import argparse
import hashlib
import json
import re
from html.parser import HTMLParser
from pathlib import Path


class EntryPoints(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = set()

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if tag == "script" and data.get("type") == "module" and "src" in data:
            self.scripts.add(data["src"])


def _read(path, limit):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError(f"静态文件缺失或无效 {path.name}")
    return path.read_bytes()


def check(dist, base, kvm):
    if not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)*", base):
        raise ValueError("站点前缀无效")
    settings = json.loads(_read(dist / "orbit-build.json", 2 << 20))
    if (
        not isinstance(settings, dict)
        or settings.get("platform") != "linux"
        or settings.get("base") != base
        or settings.get("kvm") is not kvm
    ):
        raise ValueError("面板的 Linux、站点前缀或 KVM 开关与部署目标不一致")
    entries = settings.get("entries")
    hashes = settings.get("assets")
    assets = dist / "assets"
    if (
        assets.is_symlink()
        or not isinstance(hashes, dict)
        or not hashes
        or not isinstance(entries, list)
        or not entries
        or any(
            not isinstance(entry, str)
            or entry not in hashes
            or not entry.endswith(".js")
            for entry in entries
        )
    ):
        raise ValueError("入口清单无效")
    page = EntryPoints()
    page.feed(_read(dist / "index.html", 4 << 20).decode("utf-8"))
    if page.scripts != {base + "/" + item for item in entries}:
        raise ValueError("index.html 入口与构建清单不符")
    has_terminal = False
    for name, digest in hashes.items():
        if not re.fullmatch(r"assets/[A-Za-z0-9_~-][A-Za-z0-9._~-]*", name):
            raise ValueError("资源路径无效")
        content = _read(dist / name, 32 << 20)
        if not content or hashlib.sha256(content).hexdigest() != digest:
            raise ValueError(f"静态资源校验失败 {name}")
        if name.endswith(".js") and b"/api/panel/terminal-slots" in content:
            has_terminal = True
    if not has_terminal:
        raise ValueError("面板中缺少原生槽接口")
    return len(hashes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", type=Path)
    parser.add_argument("--base", default="/orbit")
    parser.add_argument("--docker-only", action="store_true")
    args = parser.parse_args()
    try:
        checked = check(args.dist, args.base.rstrip("/"), not args.docker_only)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(f"Orbit 面板校验通过，已核对 {checked} 个资源及原生槽接口。")


if __name__ == "__main__":
    main()
