"""Loopback controller fixture for the opt-in Rust panel integration test."""

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "terminal"))
from test_retired_slots import Recovery  # noqa: E402
from worker import Server  # noqa: E402


def main():
    case = Recovery()
    try:
        case.setUp()
        # Uses a private temporary directory. No Docker commands, external
        # connections or guest starts may run in the Recovery fixture.
        fixture = case.local_slot(
            proxy_id="px-sample",
            proxy_url="http://fixture.invalid:3128",
            proxy_expect="192.0.2.1",
        )
        with Server(case.registry) as server:
            thread = threading.Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.01}
            )
            thread.start()
            try:
                print(server.server_port, server.token, flush=True)
                sys.stdin.buffer.read()
            finally:
                server.shutdown()
                thread.join(timeout=5)
        # A successful cycle must keep the old local identity and disk.
        restored = case.registry.select("slot")
        case.assertEqual(restored.spec["key"], fixture.spec["key"])
        case.assertEqual(restored.state, "stopped")
        case.assertTrue(restored.container.home.is_dir())
    finally:
        case.doCleanups()


if __name__ == "__main__":
    main()
