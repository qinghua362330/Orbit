"""Validate structured outputs and strict tool arguments without fetching schema URLs."""

import json
import subprocess
import sys
from functools import cache
from pathlib import Path

# Shared with the 32-byte catalog visibility bitmap in the v1 archive.
MAX_TOOL_DEFINITIONS = 256
_MEMORY_LIMIT = 256 * 1024**2
_INPUT_LIMIT = 20 * 1024**2
_WALL_TIMEOUT = 4

# Schema constructs with untrusted regular expressions or combinatorial validation
# are evaluated with a time and memory limit. Common object schemas stay in-process.
_EXPENSIVE = {
    "$ref",
    "$recursiveRef",
    "$dynamicRef",
    "pattern",
    "patternProperties",
    "uniqueItems",
    "contains",
    "allOf",
    "anyOf",
    "oneOf",
    "if",
    "not",
    "unevaluatedProperties",
    "unevaluatedItems",
    "dependentSchemas",
    "multipleOf",
}


def _complex(schema, depth=0):
    if depth > 36:
        raise ValueError("JSON schema is too deeply nested")
    if isinstance(schema, dict):
        complex_case = False
        for key, value in schema.items():
            if key in ("$ref", "$dynamicRef", "$recursiveRef") and (
                not isinstance(value, str) or not value.startswith("#")
            ):
                raise ValueError("Only local schema references are allowed")
            if _complex(value, depth + 1) or key in _EXPENSIVE:
                complex_case = True
        return complex_case
    if isinstance(schema, list):
        result = False
        for value in schema:
            result |= _complex(value, depth + 1)
        return result
    return False


def _validator(schema):
    # Debian 13's cloud image ships both modules. A new Registry has no
    # retriever, so a request can never cause a schema download.
    from jsonschema import Draft202012Validator
    from referencing import Registry

    return Draft202012Validator(schema, registry=Registry())


def prepare(schema):
    limited = _complex(schema)
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError
    except ImportError:
        # Pure adapter tests can run on the Mac without these guest packages.
        # The VM always verifies any constrained result before publishing it.
        return schema, True
    try:
        Draft202012Validator.check_schema(schema)
    except (SchemaError, ValueError, TypeError, RecursionError):
        raise ValueError("Invalid JSON schema") from None
    return schema, limited


@cache
def _darwin_memory_reader():
    """Read resident and physical bytes, including compressed memory."""
    import ctypes
    import os

    # Darwin's <sys/resource.h>, RUSAGE_INFO_V0. RLIMIT_RSS aliases
    # RLIMIT_AS and setting either can fail with EINVAL on macOS.
    class Usage(ctypes.Structure):
        _fields_ = [
            ("ri_uuid", ctypes.c_uint8 * 16),
            ("ri_user_time", ctypes.c_uint64),
            ("ri_system_time", ctypes.c_uint64),
            ("ri_pkg_idle_wkups", ctypes.c_uint64),
            ("ri_interrupt_wkups", ctypes.c_uint64),
            ("ri_pageins", ctypes.c_uint64),
            ("ri_wired_size", ctypes.c_uint64),
            ("ri_resident_size", ctypes.c_uint64),
            ("ri_phys_footprint", ctypes.c_uint64),
            ("ri_proc_start_abstime", ctypes.c_uint64),
            ("ri_proc_exit_abstime", ctypes.c_uint64),
        ]

    read = getattr(ctypes.CDLL(None, use_errno=True), "proc_pid_rusage", None)
    if read is None:
        raise OSError("proc_pid_rusage unavailable")
    read.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.POINTER(Usage))
    read.restype = ctypes.c_int

    def memory(pid):
        # Share the ABI binding, never a sample buffer between worker threads.
        usage = Usage()
        if read(pid, 0, ctypes.byref(usage)) != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        return max(usage.ri_resident_size, usage.ri_phys_footprint)

    return memory


def _darwin_validate(command, payload, options):
    """Monitor from the parent even when a regex holds the child's GIL."""
    import os
    import selectors
    import time

    memory = _darwin_memory_reader()
    deadline = time.monotonic() + _WALL_TIMEOUT
    pending = memoryview(payload)
    with subprocess.Popen(command, stdin=subprocess.PIPE, **options) as child:
        try:
            # Never block writing a large schema to a slow or stuck validator.
            with selectors.DefaultSelector() as writes:
                fd = child.stdin.fileno()
                os.set_blocking(fd, False)
                writes.register(fd, selectors.EVENT_WRITE)
                while child.poll() is None:
                    wait = min(0.005, deadline - time.monotonic())
                    if wait <= 0:
                        return False
                    try:
                        if memory(child.pid) > _MEMORY_LIMIT:
                            return False
                    except ProcessLookupError:
                        # The worker may have exited between poll and sample.
                        break
                    if pending:
                        if writes.select(wait):
                            try:
                                sent = os.write(fd, pending)
                            except BlockingIOError:
                                continue
                            pending = pending[sent:]
                            if not pending:
                                writes.unregister(fd)
                                child.stdin.close()
                    else:
                        try:
                            child.wait(timeout=wait)
                        except subprocess.TimeoutExpired:
                            pass
            return not pending and child.poll() == 0 and time.monotonic() <= deadline
        finally:
            if child.poll() is None:
                child.kill()


def matches(contract, value):
    schema, limited = contract
    try:
        if not limited:
            return _validator(schema).is_valid(value)
        command = [sys.executable, "-I", "-B", str(Path(__file__).resolve())]
        payload = json.dumps(
            [schema, value], allow_nan=False, ensure_ascii=False
        ).encode()
        if len(payload) > _INPUT_LIMIT:
            return False
        options = dict(
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={"LANG": "C.UTF-8"},
        )
        if sys.platform == "darwin":
            return _darwin_validate(command, payload, options)
        checked = subprocess.run(
            command, input=payload, check=False, timeout=_WALL_TIMEOUT, **options
        )
        return checked.returncode == 0
    except (
        ImportError,
        OSError,
        subprocess.SubprocessError,
        ValueError,
        TypeError,
        RecursionError,
        ArithmeticError,
    ):
        return False


def _validate():
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (_MEMORY_LIMIT, _MEMORY_LIMIT))
    raw = sys.stdin.buffer.read(_INPUT_LIMIT + 1)
    if len(raw) > _INPUT_LIMIT:
        return 2
    spec, value = json.loads(raw)
    valid = _validator(spec).is_valid(value)
    # Darwin reports ru_maxrss in bytes. Reject short-lived peaks between
    # watchdog samples, including objects already released by the validator.
    if (
        sys.platform == "darwin"
        and resource.getrusage(resource.RUSAGE_SELF).ru_maxrss > _MEMORY_LIMIT
    ):
        return 2
    return 0 if valid else 1


if __name__ == "__main__":
    raise SystemExit(_validate())
