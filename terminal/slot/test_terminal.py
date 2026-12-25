"""控制终端、JSON 管道、进程组回收与并发关闭测试。"""

import concurrent.futures
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from runtime import Slot
from schema import Request
from terminal import Terminal


class TerminalTests(unittest.TestCase):
    def fixture(self, script):
        root = self.enterContext(tempfile.TemporaryDirectory())
        fixture = Path(root) / "claude"
        fixture.write_text(f"#!{sys.executable} -I\n" + script)
        fixture.chmod(0o700)
        return fixture

    def launch(self, script, extra=()):
        fixture = self.fixture(script)
        root = str(fixture.parent)
        terminal = Terminal(
            [
                str(fixture),
                "--restricted",
                "-p",
                "--tools",
                "",
                "--strict-mcp-config",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                *extra,
            ],
            root,
            {"PATH": root},
        )
        self.addCleanup(terminal.close)
        return terminal

    def assert_gone(self, pid):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.01)
        self.fail(f"test process still present: {pid}")

    def test_reject_arbitrary_command_and_options(self):
        with self.assertRaises(ValueError):
            Terminal([sys.executable], os.getcwd(), {"PATH": os.defpath})
        with self.assertRaises(OSError):
            self.launch("raise SystemExit(0)", extra=["--unsupported"])

    def test_runtime_handshake_and_reuse_with_mcp(self):
        fixture = self.fixture("""
import sys, json, os
assert "--mcp-config" in sys.argv and "--system-prompt-file" in sys.argv
init = json.loads(sys.stdin.readline())
assert init["request"]["subtype"] == "initialize"
print(json.dumps({"type": "control_response", "response": {
    "request_id": init["request_id"], "subtype": "success"}}), flush=True)
msg = json.loads(sys.stdin.readline())["message"]
print(json.dumps({"type": "stream_event", "event": {
    "pid": os.getpid(), "content": msg["content"]}}), flush=True)
""")
        options = {
            "model": "sonnet",
            "max_tokens": 512,
            "system": "test",
            "tools": [{"name": "lookup", "input_schema": {"type": "object"}}],
            "output_config": {"effort": "low"},
        }
        slot = Slot("local")
        self.addCleanup(slot.close)
        env = {"PATH": str(fixture.parent), "HOME": str(fixture.parent)}
        with patch.dict(os.environ, env, clear=True):
            slot.warming = True
            slot.launch(Request(options, prepare=True), "http://127.0.0.1:1", 5)
            pid = slot.terminal.process.pid
            slot.warming = False
            req = Request(
                {
                    **options,
                    "messages": [{"role": "user", "content": "中文"}],
                }
            )
            slot.launch(req, "http://127.0.0.1:1", 5)
            self.assertTrue(slot.reused)
            self.assertEqual(next(slot.events), {"pid": pid, "content": "中文"})

    def test_controlling_tty_and_clean_pipes(self):
        terminal = self.launch("""
import os, sys
assert os.getsid(0) == os.getpid() == os.getpgrp()
assert not os.isatty(0) and not os.isatty(1) and os.isatty(2)
fd = os.open('/dev/tty', os.O_RDWR)
assert os.tcgetpgrp(fd) == os.getpgrp()
assert os.get_terminal_size(fd) == (120, 30)
os.write(fd, b'x' * 1000000)
os.close(fd)
print('diagnostic', file=sys.stderr)
print(os.getpid(), flush=True)
sys.stdout.buffer.write(sys.stdin.buffer.read())
""")
        expected = "中文\r\n\x00".encode()
        output, stderr = terminal.process.communicate(input=expected, timeout=8)
        self.assertEqual(terminal.process.returncode, 0)
        self.assertIsNone(stderr)
        pid, payload = output.split(b"\n", 1)
        self.assertEqual(int(pid), terminal.process.pid)
        self.assertNotEqual(terminal._runner.pid, terminal.process.pid)
        self.assertEqual(payload, expected)

    def test_interrupt(self):
        terminal = self.launch("""
import signal, time
signal.signal(signal.SIGINT, signal.SIG_DFL)
print('ready', flush=True)
time.sleep(10)
""")
        self.assertEqual(terminal.process.stdout.readline(), b"ready\n")
        terminal.interrupt()
        self.assertEqual(terminal.process.wait(timeout=3), -signal.SIGINT)
        terminal.close()
        terminal.interrupt()

    def test_idle_close_flushes_but_a_lost_owner_cannot_trigger_an_extra_turn(self):
        for idle in (True, False):
            with self.subTest(idle=idle):
                terminal = self.launch("""
import os, signal, sys, time
from pathlib import Path
def on_term(*_):
    Path("flushed").write_text("idle")
    sys.exit(0)
signal.signal(signal.SIGTERM, on_term)
print(os.getcwd(), flush=True)
while True:
    time.sleep(1)
""")
                folder = Path(terminal.process.stdout.readline().decode().strip())
                terminal.close(idle=idle)
                self.assertEqual(
                    terminal.process.returncode, 0 if idle else -signal.SIGKILL
                )
                self.assertEqual((folder / "flushed").exists(), idle)

    def test_waiting_cli_cannot_react_to_the_loss_of_its_bridge(self):
        terminal = self.launch("""
import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
pid = os.fork()
if not pid:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    print(os.getcwd(), flush=True)
    while True:
        time.sleep(1)
os.waitpid(pid, 0)
Path("unexpected-follow-up").write_text("tool disconnected")
""")
        folder = Path(terminal.process.stdout.readline().decode().strip())
        terminal._control.close()
        self.assertEqual(terminal.process.wait(timeout=3), -signal.SIGKILL)
        self.assertFalse((folder / "unexpected-follow-up").exists())

    def test_concurrent_close_unblocks_reader_and_kills_ignoring_group(self):
        terminal = self.launch("""
import signal, time, subprocess, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
subprocess.Popen([sys.executable, '-I', '-B', '-c', "import os, time; print(os.getpid(),flush=True); time.sleep(15)"])
time.sleep(15)
""")
        process = terminal.process
        child = int(process.stdout.readline())
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            reader = pool.submit(process.stdout.read)
            time.sleep(0.05)
            self.assertFalse(reader.done())
            cleanup = [pool.submit(terminal.close) for _ in range(3)]
            for pending in cleanup:
                pending.result(timeout=4)
            self.assertEqual(reader.result(timeout=1), b"")
        self.assertEqual(process.returncode, -signal.SIGKILL)
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.stdout.closed)
        self.assert_gone(process.pid)
        self.assert_gone(child)
        self.assert_gone(terminal._runner.pid)

    def test_owner_disconnect_reaps_busy_cli(self):
        terminal = self.launch("""
import os, signal
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("ready", flush=True)
while True:
    os.write(2, b"x" * 65536)
""")
        self.assertEqual(terminal.process.stdout.readline(), b"ready\n")
        terminal._control.close()
        self.assertEqual(terminal.process.wait(timeout=3), -signal.SIGKILL)
        self.assert_gone(terminal.process.pid)

    def check_orphan(self, detached):
        terminal = self.launch(f"""
import os, sys, subprocess
readfd, writefd = os.pipe()
code = '''
import os, signal, sys, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(os.getpid(), flush=True)
os.write(int(sys.argv[1]), b"x")
time.sleep(15)
'''
subprocess.Popen([sys.executable, '-I', '-B', '-c', code, str(writefd)],
    pass_fds=(writefd,), start_new_session={detached})
os.close(writefd)
assert os.read(readfd, 1) == b"x"
raise SystemExit(17)
""")
        child = int(terminal.process.stdout.readline())
        self.assertEqual(terminal.process.wait(timeout=3), 17)
        self.assert_gone(child)
        self.assert_gone(terminal.process.pid)

    def test_leader_exit_reaps_remaining_group(self):
        self.check_orphan(False)

    @unittest.skipUnless(sys.platform == "linux", "Linux child subreaper")
    def test_leader_exit_reaps_detached_child(self):
        self.check_orphan(True)


if __name__ == "__main__":
    unittest.main()
