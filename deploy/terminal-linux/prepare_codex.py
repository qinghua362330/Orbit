"""Verify or stage the pinned Linux amd64 Codex kernel for an Orbit release."""

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import stat
import struct
from pathlib import Path
from urllib.parse import urlsplit

MANIFEST = Path(__file__).absolute().parent.parent / "payload.json"
NAME = "kin-codex-kernel"
REPO = "dofastted/vm2api"
ASSET_HOSTS = {"release-assets.githubusercontent.com", "objects.githubusercontent.com",
               "github-releases.githubusercontent.com"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


@contextlib.contextmanager
def directory(path, *, destination=False, create=False):
    """Pin each component by fd. Only the release root and its bin/ may be created."""
    require(path.anchor == "/" and ".." not in path.parts and (not destination or len(path.parts) >= 3),
            "请指定无 .. 的独立绝对路径")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        fd = os.open("/", flags)
        stack.callback(os.close, fd)
        for index, name in enumerate(path.parts[1:], 1):
            owned = destination and index >= len(path.parts) - 2
            if owned and create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, 0o700, dir_fd=fd)
                    os.fsync(fd)
            try:
                fd = os.open(name, flags, dir_fd=fd)
            except FileNotFoundError:
                if not owned or create:
                    raise
                yield None
                return
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if owned:
                require(info.st_uid == os.geteuid() and not info.st_mode & 0o022,
                        "发行目录和 bin 需由当前用户持有且不可由组或其他用户写入")
            elif destination:
                require(not info.st_mode & 0o022 or info.st_mode & stat.S_ISVTX,
                        "发行目录的上级路径不可由其他用户任意改写")
        yield fd


def read_file(fd, name, limit, *, installed=False):
    before = os.stat(name, dir_fd=fd, follow_symlinks=False)
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1, "仅接受独立普通文件，禁止链接")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(os.path.samestat(before, info) and info.st_nlink == 1, "文件在校验时发生变化")
        if installed:
            require(info.st_uid == os.geteuid() and not info.st_mode & 0o7022
                    and info.st_mode & 0o500 == 0o500, "现有内核需由当前用户持有、可执行且权限安全")
        require(0 < info.st_size <= limit, "文件长度不符")
        raw = stream.read(limit + 1)
        require(len(raw) == info.st_size, "文件长度不符")
        return raw


def read_source(path, limit):
    with directory(path.parent) as fd:
        return read_file(fd, path.name, limit)


def kernel_pin():
    doc = json.loads(read_source(MANIFEST, 1024 * 1024))
    tag = doc["release"]
    require(doc["repo"] == REPO and re.fullmatch(r"payload-[A-Za-z0-9._-]{1,128}", tag)
            and ".." not in tag, "发行仓库或标签不符")
    path = "bin/" + NAME
    matches = [row for row in doc["files"] if row.get("path") == path or row.get("asset") == NAME]
    require(len(matches) == 1, "清单中的 Codex 内核缺失或重复")
    pin = matches[0]
    require(pin["path"] == path and pin["asset"] == NAME and pin.get("release", tag) == tag
            and type(pin["size"]) is int and 120 <= pin["size"] <= 128 * 1024 * 1024
            and re.fullmatch(r"[0-9a-f]{64}", pin["sha256"]), "Codex 内核清单无效")
    return pin, f"https://github.com/{REPO}/releases/download/{tag}/{NAME}"


def verify(raw, pin):
    require(len(raw) == pin["size"] and hashlib.sha256(raw).hexdigest() == pin["sha256"],
            "Codex 内核长度或 SHA-256 不符，拒绝安装")
    # Linux binaries may use either the System V or GNU OS ABI. Check the entry
    # point against an executable PT_LOAD segment without ever executing the asset.
    error = "需要 Linux amd64 ELF 可执行文件"
    require(raw[:7] == b"\x7fELF\x02\x01\x01" and raw[7] in (0, 3), error)
    kind, arch, version, entry, offset = struct.unpack_from("<HHIQQ", raw, 16)
    header, stride, count = struct.unpack_from("<HHH", raw, 52)
    require(kind in (2, 3) and arch == 62 and version == 1 and header == 64
            and stride == 56 and offset >= header and offset + count * stride <= len(raw), error)
    executable = False
    for i in range(count):
        typ, flags, pos, addr, _, size, mem, _ = struct.unpack_from("<II6Q", raw, offset + i * stride)
        if typ == 1:
            require(size <= mem and pos + size <= len(raw), error)
            if flags & 1 and addr <= entry < addr + size:
                executable = True
    require(executable, error)


def download(url, size):
    """Use HTTPS only. Do not inherit proxies, send credentials, or log signed URLs."""
    for hop in range(4):
        require(url and url.isascii() and all(32 < ord(c) < 127 for c in url), "下载地址无效")
        try:
            parts = urlsplit(url)
        except ValueError:
            raise ValueError("下载地址无效") from None
        allowed = ASSET_HOSTS if hop else {"github.com"}
        require(parts.scheme == "https" and parts.netloc in allowed and not parts.fragment
                and parts.path.startswith("/") and not parts.path.startswith("//")
                and "\\" not in url, "仅允许 GitHub Release 的 HTTPS 下载地址")
        with contextlib.closing(http.client.HTTPSConnection(parts.netloc, timeout=60)) as conn:
            target = parts.path + ("?" + parts.query if parts.query else "")
            conn.request("GET", target, headers={"User-Agent": "Orbit-Codex-Installer"})
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    url = response.getheader("Location")
                    continue
                require(response.status == 200, f"下载 Codex 内核失败，HTTP {response.status}")
                require(response.getheader("Content-Length") in (None, str(size)), "下载长度不符")
                return response.read(size + 1)
    raise ValueError("GitHub Release 重定向次数超限")


def present(fd, pin):
    if fd is None:
        return False
    try:
        raw = read_file(fd, NAME, pin["size"], installed=True)
    except FileNotFoundError:
        return False
    verify(raw, pin)
    return True


def publish(fd, raw):
    # Publish a fully synced executable with link(2), which cannot replace a
    # competing writer's file, even if it appeared just after the last check.
    tmp = ".codex-" + secrets.token_hex(16) + ".tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    handle = os.open(tmp, flags, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fchmod(handle, 0o755)
            os.fsync(handle)
        os.link(tmp, NAME, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        os.unlink(tmp, dir_fd=fd)
    os.fsync(fd)


def prepare(args):
    pin, url = kernel_pin()
    if args.source:
        raw = read_source(args.source, pin["size"])
        verify(raw, pin)
    if args.release_root:
        path = args.release_root / "bin"
        with directory(path, destination=True) as fd:
            if fd is not None:
                fcntl.flock(fd, fcntl.LOCK_SH)
            if present(fd, pin):
                return "已有内核校验通过", pin
    if args.download:
        try:
            raw = download(url, pin["size"])
        except (OSError, http.client.HTTPException) as exc:
            raise ValueError("GitHub Release 下载失败，请检查 HTTPS 连接") from exc
        verify(raw, pin)
    if args.check:
        require(args.source or args.download, "指定发行目录尚未安装 Codex 内核")
        return "来源校验通过，未写入", pin
    with directory(path, destination=True, create=True) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if present(fd, pin):
            return "已有内核校验通过", pin
        publish(fd, raw)
        require(present(fd, pin), "安装后未找到内核")
    return "已安装", pin


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-root", type=Path, help="发行目录的绝对路径，目标为 bin/kin-codex-kernel")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--source", type=Path, help="本机原版 Codex 内核文件的绝对路径")
    source.add_argument("--download", action="store_true", help="从清单指定的 GitHub Release 下载")
    parser.add_argument("--check", action="store_true", help="只校验，不创建目录或写入文件")
    args = parser.parse_args(argv)
    if not args.check and not (args.release_root and (args.source or args.download)):
        parser.error("安装需指定 --release-root，并选择 --source 或 --download")
    if not (args.release_root or args.source or args.download):
        parser.error("请指定 --release-root、--source 或 --download")
    try:
        message, pin = prepare(args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        parser.error(str(error))
    print(message, NAME, "sha256=" + pin["sha256"], "size=" + str(pin["size"]))


if __name__ == "__main__":
    main()
