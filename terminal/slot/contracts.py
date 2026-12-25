"""Validate structured outputs and strict tool arguments without fetching schema URLs."""

import json
import subprocess
import sys
from pathlib import Path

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


def matches(contract, value):
    schema, limited = contract
    try:
        if not limited:
            return _validator(schema).is_valid(value)
        checked = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve())],
            input=json.dumps(
                [schema, value], allow_nan=False, ensure_ascii=False
            ).encode(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=4,
            cwd="/",
            env={"LANG": "C.UTF-8"},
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


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    resource.setrlimit(resource.RLIMIT_AS, (256 * 1024**2, 256 * 1024**2))
    raw = sys.stdin.buffer.read(20 * 1024**2 + 1)
    if len(raw) > 20 * 1024**2:
        raise SystemExit(2)
    spec, value = json.loads(raw)
    raise SystemExit(0 if _validator(spec).is_valid(value) else 1)
