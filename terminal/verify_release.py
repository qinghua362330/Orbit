"""在本机复核官方签名和项目固定版本。可选核对一台已运行的虚拟机。"""

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from slot.official import CLI_PATH, CLI_PLATFORM, CLI_SHA, CLI_SIZE, CLI_VERSION, PINS

# Published at https://code.claude.com/docs/en/setup#binary-integrity-and-code-signing
SIGNER = "31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE"
RELEASE = Path(__file__).resolve().with_name("release")


def verify_manifest(directory=RELEASE):
    if not shutil.which("gpg") or not shutil.which("gpgv"):
        raise ValueError("独立验签需要 GnuPG（gpg 和 gpgv）。")
    # Use a disposable keyring. No imports into a personal profile, network
    # retrieval, or execution of the binary being verified.
    with tempfile.TemporaryDirectory(prefix="release-") as tmp:
        ring = str(Path(tmp, "release.gpg"))
        env = {"GNUPGHOME": tmp, "HOME": tmp, "PATH": os.environ["PATH"]}

        def run(args, data):
            check = subprocess.run(
                args,
                check=False,
                input=data,
                capture_output=True,
                env=env,
                cwd=tmp,
                timeout=20,
            )
            if check.returncode:
                raise ValueError("无法核验官方发布清单签名。")
            return check.stdout

        manifest = (directory / "manifest.json").read_bytes()
        run(
            [
                "gpg",
                "--batch",
                "--no-options",
                "--no-autostart",
                "--dearmor",
                "--output",
                ring,
            ],
            (directory / "claude-code.asc").read_bytes(),
        )
        result = run(
            [
                "gpgv",
                "--status-fd",
                "1",
                "--keyring",
                ring,
                str(directory / "manifest.json.sig"),
                "-",
            ],
            manifest,
        )
        if not any(
            line.startswith(b"[GNUPG:] VALIDSIG " + SIGNER.encode("ascii") + b" ")
            for line in result.splitlines()
        ):
            raise ValueError("官方签名公钥指纹不匹配。")
    data = json.loads(manifest)
    if data["version"] != CLI_VERSION or PINS[CLI_PLATFORM] != (CLI_SHA, CLI_SIZE):
        raise ValueError("版本、长度或 SHA-256 与官方清单不符。")
    for platform, (digest, size) in PINS.items():
        entry = data["platforms"][platform]
        if (
            entry["binary"] != "claude"
            or entry["size"] != size
            or entry["checksum"] != digest
        ):
            raise ValueError("版本、长度或 SHA-256 与官方清单不符。")


def verify_vm(name):
    if not re.fullmatch(r"slot(?:[1-9][0-9]{0,3})?", name):
        raise ValueError("无效的槽位编号。")
    os.environ["SLOT_INSTANCE"] = name
    import vm

    # This command uses the existing private SSH connection settings. It
    # never provisions, starts or updates a guest and never invokes Claude.
    if vm.INSTANCE != name:
        raise ValueError("槽位编号不一致。")
    result = vm.guest(
        f"test -f {CLI_PATH} && test ! -L {CLI_PATH} && test -x {CLI_PATH} && "
        f"/usr/bin/sha256sum -- {CLI_PATH}",
        capture_output=True,
        timeout=30,
    )
    if result.stdout.strip() != f"{CLI_SHA}  {CLI_PATH}".encode():
        raise ValueError("虚拟机内的文件与官方清单不符。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slot", help="已启动的槽位编号，例如 slot 或 slot2")
    args = parser.parse_args()
    try:
        verify_manifest()
        print("Anthropic 发布签名、公钥指纹和项目固定值一致。")
        print(f"Claude Code {CLI_VERSION} · {CLI_PLATFORM} · {CLI_SIZE} 字节")
        print(f"SHA-256  {CLI_SHA}")
        if args.slot:
            verify_vm(args.slot)
            print(f"{args.slot} 内的实际文件与已签名的发布清单一致。")
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    except (KeyError, TypeError, OSError, subprocess.SubprocessError):
        raise SystemExit("核验未完成。请检查发布文件和指定虚拟机的运行状态。") from None


if __name__ == "__main__":
    main()
