"""The only command allowed by guest sshd. No shell or credential arguments."""
import contextlib
import os
import sys
from pathlib import Path

API = "/opt/orbit"
IDENTITY = Path("/run/orbit/identity.json")


def main():
    if os.getuid() != 32271:
        return 2
    action = os.environ.get("SSH_ORIGINAL_COMMAND")
    os.umask(0o077)
    os.environ.clear()
    os.environ.update(
        HOME="/home/slot",
        USER="slot",
        LOGNAME="slot",
        LANG="C.UTF-8",
        PATH="/home/slot/.local/bin:/usr/local/bin:/usr/bin:/bin",
        TERM="xterm-256color",
        DISABLE_AUTOUPDATER="1",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
    )
    if action == "verify" and not os.isatty(0):
        print(IDENTITY.read_text())
        return 0
    os.chdir(API)
    sys.path.insert(0, API)
    if action == "attach" and os.isatty(0):
        import attach

        return attach.main()
    if action not in ("native", "demo", "deepseek") or os.isatty(0):
        return 2
    import gateway

    # The standard gateway already listens on 127.0.0.1:8787, owns the
    # abstract console socket and closes on control-pipe EOF. Supplying a
    # listener hook enables the pinned CLI version line used by Linux fleet.
    sys.argv = ["gateway.py", "--managed", "--" + action]
    return gateway.main(managed_listener=lambda _: contextlib.nullcontext())


if __name__ == "__main__":
    raise SystemExit(main())
