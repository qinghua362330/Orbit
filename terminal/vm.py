"""Local Apple Silicon VM runner. No account APIs, profile imports, or shared folders."""

import argparse
import hashlib
import io
import os
import platform
import re
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
DEFAULT = (
    Path.home()
    / "Documents"
    / "Codex"
    / "work"
    / ("kin-" + hashlib.sha256(str(BASE.parent).encode()).hexdigest()[:10])
)
STATE = Path(os.environ.get("SLOT_VM_HOME", str(DEFAULT))).resolve()
LIMA = STATE / "lima" / "bin" / "limactl"
INSTANCE = os.environ.get("SLOT_INSTANCE", "slot")
if not re.fullmatch(r"slot(?:[1-9][0-9]{0,3})?", INSTANCE):
    raise SystemExit("虚拟机名称无效。")
VM = STATE / "vm" / INSTANCE
LIMA_URL = "https://github.com/lima-vm/lima/releases/download/v2.3.2/lima-2.3.2-Darwin-arm64.tar.gz"
LIMA_SHA = "40fcf4757d218735382c25ac69b82eb6cff87e85f55eb476352372080d92cf51"
DEBIAN_URL = "https://cloud.debian.org/images/cloud/trixie/20261217-2695/debian-13-genericcloud-arm64-20261217-2695.qcow2"
DEBIAN_SHA = "d9edec26f04bb196caa6d49e351be5b2b1e34db01cfb954b4a70da605b4c64e2128b7520c8ca25e226da2c504ca56c35df186c3ee62368aa62b5a615c283135c"


def verify(path, expected):
    with path.open("rb") as f:
        actual = hashlib.file_digest(
            f, "sha512" if len(expected) == 128 else "sha256"
        ).hexdigest()
    if actual != expected:
        raise SystemExit(f"{path.name} 校验失败，未使用该文件。")


def fetch(name, url, expected):
    dest = STATE / name
    if not dest.exists():
        print(f"正在获取 {name} …", flush=True)
        partial = STATE / (name + ".part")
        subprocess.run(
            [
                "/usr/bin/curl",
                "-q",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "-fLsS",
                "--retry",
                "4",
                "--connect-timeout",
                "20",
                "-C",
                "-",
                "-o",
                str(partial),
                url,
            ],
            check=True,
        )
        verify(partial, expected)
        partial.rename(dest)
    else:
        verify(dest, expected)
    return dest


def host():
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise SystemExit(
            "该启动器用于 Apple Silicon Mac。已在 Linux 环境中可直接运行 slot/gateway.py。"
        )
    os.umask(0o077)
    STATE.mkdir(parents=True, mode=0o700, exist_ok=True)
    st = STATE.stat()
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        raise SystemExit("请使用当前用户私有的 700 数据目录。")
    if len(os.fsencode(VM)) > 72:
        raise SystemExit("Lima 套接字路径过长，请用 SLOT_VM_HOME 指定较短的私有路径。")
    if not LIMA.is_file():
        archive = fetch("lima.tgz", LIMA_URL, LIMA_SHA)
        folder = STATE / "lima"
        folder.mkdir(exist_ok=True)
        subprocess.run(["/usr/bin/tar", "-xzf", archive, "-C", folder], check=True)
    env = {
        "HOME": os.environ["HOME"],
        "PATH": str(LIMA.parent) + ":/usr/bin:/bin:/usr/sbin:/sbin",
        "LANG": "en_US.UTF-8",
        "LIMA_HOME": str(VM.parent),
        "LIMA_CACHE_DIR": str(STATE / "cache"),
        "XDG_CACHE_HOME": str(STATE / "cache"),
    }
    for name in ("TMPDIR", "USER", "LOGNAME", "TERM"):
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def lima(env, *args, **kw):
    return subprocess.run([str(LIMA), *args], env=env, cwd=STATE, check=True, **kw)


def prepare(env, managed=False):
    creating = not (VM / "lima.yaml").exists()
    if creating:
        disk = fetch("debian.qcow2", DEBIAN_URL, DEBIAN_SHA)
        yaml = STATE / (INSTANCE + ".yaml")
        yaml.write_text(
            (BASE / "debian.yaml").read_text().replace("IMAGE_URL", disk.as_uri())
        )
        lima(env, "validate", str(yaml))
    if managed:
        if not creating:
            status = lima(
                env,
                "list",
                "--format",
                "{{.Status}}",
                INSTANCE,
                stdout=subprocess.PIPE,
                text=True,
            ).stdout.strip()
            if status == "Running":
                return
            if status != "Stopped":
                raise SystemExit("虚拟机状态异常，请查看 vm.py status。")
        # The console records ownership before we can start a guest. If a
        # cancellation closes stdin in this gap, no untracked VM is created.
        print("@slot:poweron", flush=True)
        if sys.stdin.buffer.readline(6) != b"start\n":
            raise SystemExit("启动已取消。")
    if creating:
        lima(env, "start", "--tty=false", "--name=" + INSTANCE, str(yaml))
    else:
        lima(env, "start", "--tty=false", INSTANCE)


def ssh_command():
    conf = VM / "ssh.config"
    if not conf.is_file():
        raise SystemExit("未找到 Lima SSH 配置。")
    hostname = next(
        line.split()[1]
        for line in conf.read_text().splitlines()
        if line.startswith("Host ")
    )
    return [
        "/usr/bin/ssh",
        "-F",
        str(conf),
        "-o",
        "ForwardAgent=no",
        "-o",
        "ForwardX11=no",
        "-o",
        "BatchMode=yes",
        "-S",
        "none",
        "-o",
        "ServerAliveInterval=15",
    ], hostname


def guest(command, **kwargs):
    cmd, hostname = ssh_command()
    return subprocess.run([*cmd, "-T", hostname, command], check=True, **kwargs)


def deploy():
    # Only installation needs the pin. Rust invokes `vm.py attach` with -I,
    # so its SSH handoff must use only the standard library on the host.
    from slot.official import CLI_PATH, CLI_SHA, CLI_URL

    # Only these packaged files (never a host directory or login profile) enter the guest.
    helper = BASE.parent / "bin" / "kin-terminal-guest"
    if not helper.is_file() or helper.is_symlink() or not os.access(helper, os.X_OK):
        raise SystemExit("未找到虚拟机的 Rust 终端，请先构建终端组件。")
    with helper.open("rb") as f:
        header = f.read(20)
    if not header.startswith(b"\x7fELF\x02\x01") or header[18:20] != b"\xb7\0":
        raise SystemExit("Rust 终端需要 Linux ARM64 可执行文件。")
    remote = str(CLI_PATH)
    # Pin the original vendor executable. Never run an unverified replacement.
    installed = guest(
        f"if test -x {remote}; then echo yes; fi", capture_output=True
    ).stdout
    if installed.strip() != b"yes":
        cli = fetch("claude-linux-arm64", CLI_URL, CLI_SHA)
        with cli.open("rb") as f:
            guest(
                f"""set -eu
umask 077
mkdir -p /home/slot/.local/bin
tmp=$(mktemp /home/slot/.local/bin/.incoming.XXXXXXXX)
cat > "$tmp"
echo "{CLI_SHA}  $tmp" | sha256sum -c -
chmod 700 "$tmp"
mv -n "$tmp" {remote}
test -x {remote}
""",
                stdin=f,
            )
    data = io.BytesIO()
    files = (
        "admission",
        "attach",
        "archive",
        "bridge",
        "browserlogin",
        "signin_browser",
        "proxy_bridge",
        "proxyenv",
        "privacy",
        "quota",
        "resident",
        "contracts",
        "media",
        "openai_input",
        "openai_web",
        "turn_options",
        "gateway",
        "meter",
        "mock_model",
        "official",
        "openai_compat",
        "runtime",
        "schema",
        "terminal",
        "demo",
        "demo_files",
        "bench",
        "bench_native",
        "deepseek_check",
        "test_admission",
        "test_cli_compat",
        "test_cli_sandbox",
        "test_legacy_chat",
        "test_reordered_tools",
        "test_tool_delta",
        "test_native_tool_content",
        "test_dispatch",
        "test_meter_windows",
        "test_preclaim",
        "test_gateway",
        "test_demo_tools",
        "test_media",
        "test_parity",
        "test_hosted",
        "test_archive",
        "test_recovery",
        "test_terminal",
        "test_lifecycle",
        "test_batch",
        "test_extra",
        "test_openai",
        "test_client",
        "test_native",
        "test_official",
        "test_meter",
        "test_deepseek",
        "test_warm",
        "test_sessions",
        "test_simcache",
        "test_resident",
        "test_contracts",
        "test_guest_controls",
        "test_privacy",
        "test_quota",
        "test_passive_quota",
        "test_subscription",
    )
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        tar.add(helper, arcname=helper.name, recursive=False)
        for name in files:
            f = BASE / "slot" / (name + ".py")
            if not f.is_file() or f.is_symlink():
                raise SystemExit(f"缺少源码 {name}.py")
            tar.add(f, arcname=f.name, recursive=False)
        policy = BASE / "slot" / "fixtures" / "admission-v1.json"
        if not policy.is_file() or policy.is_symlink() or policy.parent.is_symlink():
            raise SystemExit("缺少测试用的调度策略样本")
        tar.add(policy, arcname="fixtures/admission-v1.json", recursive=False)
    guest(
        "set -eu; umask 077; mkdir -p /home/slot/api; tar -xzf - -C /home/slot/api; "
        "test -x /home/slot/api/kin-terminal-guest; test ! -L /home/slot/api/kin-terminal-guest; "
        "python3 --version; exec /usr/bin/python3 -I -B /home/slot/api/official.py --version",
        input=data.getvalue(),
    )


def main():
    arg = argparse.ArgumentParser()
    arg.add_argument(
        "action",
        choices=[
            "start",
            "stop",
            "demo",
            "native",
            "deepseek",
            "bench",
            "attach",
            "terminal",
            "test",
            "status",
            "check",
            "sync",
        ],
    )
    arg.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    arg.add_argument("--port", type=int, default=8787)
    opts = arg.parse_args()
    a = opts.action
    if not 1 <= opts.port <= 65535:
        arg.error("端口无效")
    if a == "attach":
        import fcntl
        import termios

        if not os.isatty(0):
            raise SystemExit("需要控制终端。")
        if os.getsid(0) == os.getpid():
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        if sys.platform == "linux":
            # The Rust PTY launches this exact script under isolated Python.
            # Load only the installed controller, never the working tree in HOME.
            sys.path.insert(0, str(BASE))
            if os.path.lexists(STATE / "cluster.json"):
                from cluster_engine import attach

                return attach(STATE, INSTANCE)
            from linux_docker import attach

            return attach(STATE, INSTANCE)
        cmd, hostname = ssh_command()
        os.environ["TERM"] = "xterm-256color"
        os.execv(
            cmd[0],
            [
                *cmd,
                "-e",
                "none",
                "-tt",
                hostname,
                "cd /home/slot/api && export PATH=/home/slot/.local/bin:/usr/bin:/bin && exec /usr/bin/python3 -EsB attach.py",
            ],
        )
        sys.exit(1)
    env = host()
    if a == "status":
        lima(env, "list")
        return
    if a == "stop":
        lima(env, "stop", INSTANCE)
        return
    prepare(env, managed=opts.managed)
    if a == "start":
        return
    if a == "check":
        guest("""set -eu
. /etc/os-release
test "$ID" = debian && test "$VERSION_ID" = 13
test "$(uname -m)" = aarch64 && test "$(id -u)" != 0
test ! -d /Users && test ! -S "${SSH_AUTH_SOCK:-/nonexistent}"
if grep -Eq ' - (virtiofs|9p|fuse.sshfs) ' /proc/self/mountinfo; then echo 'Unexpected host mount'; exit 1; fi
test -s /etc/machine-id
echo "$PRETTY_NAME / $(uname -m) / $(whoami)"
echo "No host mounts, no /Users, no forwarded SSH agent."
""")
        return
    deploy()
    if a == "sync":
        return
    prefix = "cd /home/slot/api && export PATH=/home/slot/.local/bin:/usr/bin:/bin && "
    if a == "test":
        guest(prefix + "exec python3 -B -m unittest discover -v")
        return
    if a == "bench":
        guest(prefix + "python3 -B bench_native.py && exec python3 -B bench.py")
        return
    cmd, hostname = ssh_command()
    if a == "terminal":
        os.execv(
            cmd[0],
            [
                *cmd,
                "-tt",
                hostname,
                "cd /home/slot && exec /usr/bin/python3 -I -B /home/slot/api/official.py",
            ],
        )
    # The sole published socket is an SSH local forward; never bind on all interfaces.
    os.execv(
        cmd[0],
        [
            *cmd,
            "-T" if opts.managed else "-tt",
            "-o",
            "ExitOnForwardFailure=yes",
            "-L",
            f"127.0.0.1:{opts.port}:127.0.0.1:8787",
            hostname,
            prefix
            + "exec /usr/bin/python3 -EsB gateway.py --"
            + a
            + (" --managed" if opts.managed else " --pinned --keep-client-key"),
        ],
    )


if __name__ == "__main__":
    main()
