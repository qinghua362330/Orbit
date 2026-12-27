"""Resource boundaries for isolated JSON schema checks, with no live services."""

import io
import resource
import signal
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import contracts


class ValidatorLimits(unittest.TestCase):
    def test_worker_cpu_linux_address_space_and_mac_peak_rss(self):
        mib = 1024**2
        for platform, peak, expected in (
            ("linux", 0, 0),
            ("darwin", 256 * mib, 0),
            ("darwin", 256 * mib + 1, 2),
        ):
            with (
                self.subTest(platform=platform, peak=peak),
                patch.object(sys, "platform", platform),
                patch.object(
                    sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"[{},1]"))
                ),
                patch.object(resource, "setrlimit") as limit,
                patch.object(
                    resource, "getrusage", return_value=SimpleNamespace(ru_maxrss=peak)
                ),
                patch.object(contracts, "_validator") as validator,
            ):
                validator.return_value.is_valid.return_value = True
                self.assertEqual(contracts._validate(), expected)
                calls = [call(resource.RLIMIT_CPU, (2, 2))]
                if platform == "linux":
                    calls.append(call(resource.RLIMIT_AS, (256 * mib, 256 * mib)))
                self.assertEqual(limit.call_args_list, calls)

    def test_linux_keeps_isolated_run_and_timeout(self):
        with (
            patch.object(sys, "platform", "linux"),
            patch.object(subprocess, "run") as run,
            patch.object(contracts, "_darwin_memory_reader") as monitor,
        ):
            run.return_value.returncode = 0
            self.assertTrue(contracts.matches(({"pattern": "^x$"}, True), "x"))
            self.assertEqual(run.call_args.args[0][:3], [sys.executable, "-I", "-B"])
            options = run.call_args.kwargs
            self.assertEqual(options["timeout"], 4)
            self.assertEqual(options["cwd"], "/")
            self.assertEqual(options["env"], {"LANG": "C.UTF-8"})
            monitor.assert_not_called()

    def run_child(self, script, payload, measure):
        # Use a real pipe and process on both platforms. Capture the exit code
        # to distinguish killing a worker from merely rejecting its result.
        spawn = subprocess.Popen
        children = []

        def remember(*args, **kwargs):
            child = spawn(*args, **kwargs)
            children.append(child)
            return child

        with (
            patch.object(subprocess, "Popen", side_effect=remember),
            patch.object(contracts, "_darwin_memory_reader", return_value=measure),
        ):
            ok = contracts._darwin_validate(
                [sys.executable, "-I", "-B", "-c", script],
                payload,
                dict(cwd="/", env={"LANG": "C.UTF-8"}),
            )
        self.assertEqual(len(children), 1)
        return ok, children[0].returncode

    def test_large_stdin_is_delivered_and_stalled_reader_is_killed(self):
        payload = b"x" * (1024**2)
        source = "import sys; assert sys.stdin.buffer.read() == b'x' * (1024**2)"
        measure = Mock(return_value=1)
        self.assertEqual(self.run_child(source, payload, measure), (True, 0))
        self.assertTrue(measure.called)
        with patch.object(contracts, "_WALL_TIMEOUT", 0.1):
            result = self.run_child(
                "import time; time.sleep(1);" + source, payload, measure
            )
        self.assertEqual(result, (False, -signal.SIGKILL))

    def test_mac_monitor_stops_worker_over_a_reduced_budget(self):
        # Touch only 32 MiB. On Linux exercise the same supervisor with a
        # simulated Darwin sample, leaving the real Linux RLIMIT_AS untouched.
        cap = 28 * 1024**2
        memory = (
            contracts._darwin_memory_reader()
            if sys.platform == "darwin"
            else Mock(return_value=cap + 1)
        )
        samples = []

        def measure(pid):
            samples.append(memory(pid))
            return samples[-1]

        with patch.object(contracts, "_MEMORY_LIMIT", cap):
            result = self.run_child(
                "import time; blob = b'x' * (32 * 1024**2); time.sleep(0.5)",
                b"x",
                measure,
            )
        self.assertEqual(result, (False, -signal.SIGKILL))
        self.assertGreater(max(samples), cap)

    def test_failed_memory_sample_rejects_the_contract(self):
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(
                contracts,
                "_darwin_memory_reader",
                return_value=Mock(side_effect=PermissionError),
            ),
        ):
            self.assertFalse(contracts.matches(({"pattern": "^x$"}, True), "x"))
