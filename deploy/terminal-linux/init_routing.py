"""Seed a missing Orbit routing.json without replacing live settings. No network or Docker."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import stat
from pathlib import Path

# Pin the public file in this release. Never copy another deployment's settings.
TEMPLATE_SHA256 = "734e1088ca7c788bd2ad35983a0055a28b4057d4bd39750fa5efd9395ee11cb5"
TEMPLATE = Path(__file__).absolute().parent.parent.parent / "config/routing.json"
NAME = "routing.json"
LIMIT = 8 * 1024 * 1024


@contextlib.contextmanager
def directory(path, private_depth=0):
    """Walk by descriptor so replacing a path component cannot redirect a write."""
    if path.anchor != "/" or ".." in path.parts or len(path.parts) <= private_depth:
        raise ValueError("请指定无 .. 的独立绝对路径")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        fd = os.open("/", flags)
        stack.callback(os.close, fd)
        for i, name in enumerate(path.parts[1:], 1):
            fd = os.open(name, flags, dir_fd=fd)
            stack.callback(os.close, fd)
            if i >= len(path.parts) - private_depth:
                info = os.fstat(fd)
                if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise ValueError("部署根目录、state 和 data 需由当前用户持有且权限为 0700")
        yield fd


def read_file(fd, name, private):
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("配置和模板必须为独立普通文件，禁止链接")
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as src:
        opened = os.fstat(src.fileno())
        if not os.path.samestat(info, opened) or opened.st_nlink != 1:
            raise ValueError("文件在检查期间发生变化")
        if private and (opened.st_uid != os.geteuid() or stat.S_IMODE(opened.st_mode) != 0o600):
            raise ValueError("已有配置需由当前用户持有且权限为 0600")
        raw = src.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError("文件过大，已停止初始化")
        return raw


def check_existing(raw):
    """Only recognize the file layout. The gateway owns migration and validation."""
    try:
        doc = json.loads(raw.decode("utf-8"))
        if isinstance(doc, dict):
            if "vendors" in doc:
                fields = {"strategy", "queue_max", "queue_timeout_ms", "max_account_switches"}
                if all(fields <= doc["vendors"][key]["scheduler"].keys()
                       for key in ("anthropic", "openai", "google")):
                    return "已保留现有的分平台配置"
            elif isinstance(doc.get("pool"), dict) and isinstance(doc.get("failover"), dict):
                return "已保留现有配置，待网关启动时迁移"
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        pass
    raise ValueError("已有 routing.json 损坏或结构无法识别，已保留原文件，请人工核查")


def seed(root, template=TEMPLATE):
    if root == Path("/"):
        raise ValueError("请指定独立部署目录")
    with directory(root / "state/data", private_depth=3) as data:
        fcntl.flock(data, fcntl.LOCK_EX)
        try:
            existing = read_file(data, NAME, private=True)
        except FileNotFoundError:
            pass
        else:
            return check_existing(existing)

        with directory(template.parent) as source:
            raw = read_file(source, template.name, private=False)
        if hashlib.sha256(raw).hexdigest() != TEMPLATE_SHA256:
            raise ValueError("模板摘要不符，请使用同一源码版本的 config/routing.json")

        # A complete, synced file becomes visible in one link(2). Unlike rename,
        # link fails if the gateway or another writer created the target first.
        tmp = ".routing-" + secrets.token_hex(16) + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=data)
        try:
            with os.fdopen(fd, "wb") as dst:
                os.fchmod(fd, 0o600)
                dst.write(raw)
                dst.flush()
                os.fsync(fd)
            os.link(tmp, NAME, src_dir_fd=data, dst_dir_fd=data, follow_symlinks=False)
        finally:
            os.unlink(tmp, dir_fd=data)
        os.fsync(data)
        return "已初始化 routing.json，待网关启动时迁移"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="Orbit 独立部署根目录")
    parser.add_argument("--template", type=Path, default=TEMPLATE, help="同版本公开路由模板")
    args = parser.parse_args(argv)
    try:
        print(seed(args.root, args.template.absolute()))
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
