"""Prepare Orbit's private image bundle from a local Docker daemon or offline saves."""

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tarfile
import tempfile
from pathlib import Path

ROLES = {"docker": "cluster", "kvm": "kvm"}
DIGEST = re.compile("sha256:[0-9a-f]{64}")
DEFAULT_ROOT = Path("/data/vm2api-fork-cc")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def inspect_archive(path, role, expected_id=None):
    """Check a single untagged image without extracting any files to disk."""
    with tarfile.open(path, "r:") as tar:
        files = {}
        for member in tar:
            name = member.name.removeprefix("./")
            require(not name.startswith("/") and ".." not in name.split("/"), "非法归档路径")
            if member.isdir():
                continue
            require(member.isfile() and name not in files, "重复或非普通归档成员")
            files[name] = member

        def read(name):
            member = files.get(name)
            require(member and 0 < member.size <= 4 * 1024 * 1024, "缺少镜像元数据或文件过大")
            with tar.extractfile(member) as stream:
                return stream.read()

        def blob(desc):
            checksum = desc["digest"]
            require(DIGEST.fullmatch(checksum), "无效的 OCI 摘要")
            name = "blobs/sha256/" + checksum[7:]
            require(name in files and files[name].size == desc["size"], "OCI 文件长度不符")
            return name

        def one(items):
            require(isinstance(items, list) and len(items) == 1, "需单平台、单镜像归档")
            return items[0]

        saved = one(json.loads(read("manifest.json")))
        require(not saved.get("RepoTags"), "请按镜像 ID 导出，不能携带可覆盖标签")
        if "repositories" in files:
            require(not json.loads(read("repositories")), "归档含旧式标签")
        raw = read(saved["Config"])
        config_id = digest(raw)
        require(saved["Config"] in {config_id[7:] + ".json", "blobs/sha256/" + config_id[7:]},
                "镜像配置 ID 不匹配")
        cfg = json.loads(raw)
        require(cfg["os"] == "linux" and cfg["architecture"] == "amd64", "需要 Linux amd64 镜像")
        labels = cfg["config"].get("Labels") or {}
        require(labels.get("vm2api.terminal." + ROLES[role]) == "1", f"{role} 镜像角色不符")
        layers = saved["Layers"]
        require(isinstance(layers, list) and layers and all(name in files for name in layers),
                "缺少镜像层")
        ids = [config_id]
        if "index.json" in files:
            # docker save with a containerd image store may wrap the manifest
            # in an additional single-platform index. Both can be engine IDs.
            index = json.loads(read("index.json"))
            for _ in range(2):
                descriptor = one(index["manifests"])
                content = read(blob(descriptor))
                checksum = digest(content)
                require(checksum == descriptor["digest"], "OCI 清单 ID 不匹配")
                ids.append(checksum)
                index = json.loads(content)
                if "manifests" not in index:
                    break
            require(blob(index["config"]) == saved["Config"], "OCI 清单与镜像配置不符")
            require([blob(layer) for layer in index["layers"]] == layers, "OCI 镜像层列表不符")
            for name in layers:
                with tar.extractfile(files[name]) as stream:
                    require(hashlib.file_digest(stream, "sha256").hexdigest() == name.rsplit("/", 1)[1],
                            "OCI 镜像层摘要不符")
        require(expected_id is None or expected_id in ids, "本机镜像 ID 和导出文件不一致")
    with path.open("rb") as stream:
        return {"ids": ids, "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}


def export_image(cli, ref, target):
    """Only inspect and save by immutable ID on the local Unix socket. Never pull."""
    require(cli.is_absolute() and ref and not ref.startswith("-"), "Docker CLI 路径或镜像名无效")
    command = [str(cli), "--host", "unix:///run/docker.sock"]
    env = {"PATH": "/usr/bin:/bin", "HOME": "/var/empty", "DOCKER_CONFIG": "/var/empty"}

    def run(args, output, timeout):
        return subprocess.run(command + args, stdin=subprocess.DEVNULL, stdout=output,
                              stderr=subprocess.DEVNULL, env=env, timeout=timeout, check=False)

    for args in (["image", "inspect"], ["inspect", "--type", "image"]):
        result = run([*args, "--format", "{{.Id}}", ref], subprocess.PIPE, 60)
        if not result.returncode:
            break
    require(not result.returncode, "本机镜像查询失败，请检查 Docker CLI 和本机镜像")
    image_id = result.stdout.decode("ascii").strip()
    require(DIGEST.fullmatch(image_id), "Docker 返回了无效的镜像 ID")
    with target.open("xb") as stream:
        for args in (["image", "save"], ["save"]):
            stream.seek(0)
            stream.truncate()
            if not run([*args, image_id], stream, 1800).returncode:
                return image_id
    raise ValueError("本机镜像导出失败，请检查 Docker CLI 和磁盘空间")


def private(path, directory=False, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    correct_type = stat.S_ISDIR(info.st_mode) if directory else (
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    )
    require(correct_type and info.st_uid == os.getuid() and info.st_mode & 0o077 == 0,
            f"需使用当前用户独占的真实目录或文件：{path}")


def prepare(args):
    root = args.root
    require(root != Path("/") and root.resolve() == root and re.fullmatch(r"/[A-Za-z0-9._/-]+", str(root)),
            "请指定不含符号链接的独立绝对路径")
    state = root / "state"
    home = state / "cluster-slots"
    worker = root / "config/worker"
    key = worker / "cluster-key"
    config = home / "cluster.json"
    images = home / "images"
    bridges = state / "data/cluster"
    for directory in (root, root / "config", worker, state, home):
        private(directory, directory=True, create=not args.verify)
    require(bridges.resolve() == bridges, "集群桥接目录不能使用符号链接")
    info = {"bridges": str(bridges), "images": {}}
    if args.verify:
        private(key)
        require(key.stat().st_size in (43, 44), "集群控制令牌长度不符")
        private(config)
        private(images, directory=True)
        saved = json.loads(config.read_bytes())
        require(isinstance(saved, dict) and re.fullmatch(r"[0-9a-f]{16}", saved["namespace"]),
                "无效的集群命名空间")
        info["namespace"] = saved["namespace"]
        for role in ROLES:
            path = images / (role + ".tar")
            private(path)
            info["images"][role] = {"archive": str(path), **inspect_archive(path, role)}
        require(info == saved, "归档 SHA-256、ID、路径或已有配置不匹配")
        return info

    require(not os.path.lexists(key) and not any(home.iterdir()),
            "已存在集群密钥或状态，拒绝覆盖。请使用 --verify 检查已有部署")
    info["namespace"] = secrets.token_hex(8)
    with tempfile.TemporaryDirectory(prefix=".bundle-", dir=home) as tmp:
        for role in ROLES:
            name = role + ".tar"
            path = Path(tmp) / name
            image_id = None
            if args.archives:
                source = args.archives / name
                require(stat.S_ISREG(source.lstat().st_mode), "请提供本机普通 tar 文件")
                with source.open("rb") as src, path.open("xb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
            else:
                image_id = export_image(args.docker_cli, getattr(args, role + "_image"), path)
            info["images"][role] = {"archive": str(images / name),
                                    **inspect_archive(path, role, image_id)}
        # Reserve a fresh directory atomically. Exclusive creation also protects
        # unrelated existing credentials if two operators run this at once.
        images.mkdir(mode=0o700)
        for path in Path(tmp).iterdir():
            os.link(path, images / path.name)
        with key.open("x", encoding="ascii") as stream:
            stream.write(secrets.token_urlsafe(32) + "\n")
    with config.open("x", encoding="utf8") as stream:
        json.dump(info, stream, indent=2)
        stream.write("\n")
    return info


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="独立部署根目录")
    parser.add_argument("--docker-cli", type=Path, default=Path("/usr/bin/docker"),
                        help="可选的本机 Docker CLI 绝对路径")
    parser.add_argument("--docker-image", default="orbit-terminal-cluster:local")
    parser.add_argument("--kvm-image", default="orbit-terminal-kvm:local")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--archives", type=Path, help="导入本机已有的 docker.tar 和 kvm.tar")
    mode.add_argument("--verify", action="store_true", help="离线核对已安装的配置与镜像")
    args = parser.parse_args(argv)
    previous = os.umask(0o077)
    try:
        info = prepare(args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, tarfile.TarError,
            subprocess.SubprocessError) as error:
        parser.error(str(error))
    finally:
        os.umask(previous)
    for role, image in info["images"].items():
        print(role, "sha256=" + image["sha256"], "ids=" + ",".join(image["ids"]))


if __name__ == "__main__":
    main()
