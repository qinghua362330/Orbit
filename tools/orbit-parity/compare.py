#!/usr/bin/env python3
"""Run the 68 fixed upstream cases against Orbit's request boundary, offline."""

import argparse
import copy
import hashlib
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
from collections import Counter, defaultdict

HERE = Path(__file__).resolve().parent
SLOT = HERE.parent.parent / "terminal" / "slot"
BASELINE = "2a3ec7378c8eb691d31bd9226d7ca38b5068cc3fd97fed8c96da5cfd0f56c728"
PATHS = {"chat": "/v1/chat/completions", "responses": "/v1/responses"}
INVALID = {
    "missing_result",
    "wrong_id",
    "duplicate_id",
    "extra_duplicate",
    "empty_id",
    "only_results",
    "calls_without_results",
    "calls_then_question",
}
CACHE = {"cache_invalid_order", "cache_too_many"}
SAFE_ERRORS = {
    "Invalid message role": "role",
    "Expected text blocks": "expected_text",
    "Last message must be user": "last_role",
    "Supply one result per tool before any additional user content": "result_order_or_duplicate",
    "Invalid tool_result": "invalid_result",
    "Unsupported block type or role": "unsupported_block",
    "Changing effort requires a new session": "effort",
    "Missing content": "missing_content",
}


def read_only(event, args):
    if event.startswith(
        ("socket.", "subprocess.", "webbrowser.", "ctypes.dlopen")
    ) or event in {
        "os.system",
        "os.fork",
        "os.exec",
        "os.posix_spawn",
        "os.remove",
        "os.rmdir",
        "os.rename",
        "os.mkdir",
        "os.link",
        "os.symlink",
        "os.chmod",
        "os.truncate",
    }:
        raise PermissionError("offline")
    if event == "open" and args[2] & (
        os.O_CREAT | os.O_RDWR | os.O_WRONLY | os.O_TRUNC
    ):
        raise PermissionError("read only")


def category(label):
    if label in INVALID:
        return "malformed_pair"
    if label in CACHE:
        return "native_cache_policy"
    if label == "invalid_role":
        return "invalid_role"
    return "ordinary"


def blocks(value):
    return value if isinstance(value, list) else []


def text_values(value):
    if isinstance(value, str):
        yield value
    for part in blocks(value):
        if part.get("type") == "text":
            yield part["text"]


def raw_calls(protocol, body):
    """Read directly from the protocol under test, before invoking Adapter."""
    if protocol == "messages":
        return [
            (b["id"], b["name"], b["input"])
            for m in body["messages"]
            for b in blocks(m.get("content"))
            if b["type"] == "tool_use"
        ]
    if protocol == "chat":
        return [
            (b["id"], b["function"]["name"], json.loads(b["function"]["arguments"]))
            for m in body["messages"]
            for b in m.get("tool_calls", [])
        ]
    return [
        (b["call_id"], b["name"], json.loads(b["arguments"]))
        for b in body["input"]
        if b.get("type") == "function_call"
    ]


def marker_locations(req, marker):
    out = ["launch"] * req.system.count(marker) if req.system else []
    for message in req.messages:
        for text in text_values(message["content"]):
            if marker in text:
                label = "reminder" if "<system-reminder>" in text else message["role"]
                out.extend([label] * text.count(marker))
    return out


def reference_facts(req, source, markers, results):
    """Count only a declared tool bound to the same ToolSearch result."""
    from schema import bridge_content
    from turn_options import PREFIX, bridge_name

    # Orbit keeps the original typed references for stable transcript keys
    # and now projects names at the CLI boundary. Inspect that projection.
    results = [
        dict(b, content=bridge_content(b["content"], req.tools)) for b in results
    ]
    requested = {}
    target = markers["mcp"]
    for message in source.get("messages", []):
        for b in blocks(message.get("content")):
            if b.get("type") == "tool_result":
                names = {
                    p["tool_name"]
                    for p in blocks(b.get("content"))
                    if p.get("type") == "tool_reference"
                }
                if names:
                    requested[b["tool_use_id"]] = names
    expected = {
        k for k, names in requested.items() if target in names and target in req.tools
    }
    alias = PREFIX + bridge_name(target)
    bridged = {b["tool_use_id"] for b in results if alias in text_values(b["content"])}
    tail = {k for k, v in req.results.items() if alias in text_values(v["content"])}
    bound = {k for k, v in getattr(req, "references", {}).items() if target in v}
    other = {
        name for names in requested.values() for name in names if name not in req.tools
    }
    unlisted = {PREFIX + bridge_name(name) for name in other}
    unexpected = any(
        text in unlisted for b in results for text in text_values(b["content"])
    ) or any(
        other.intersection(names) for names in getattr(req, "references", {}).values()
    )
    return dict(
        bridged_refs=len(bridged),
        tail_bound_refs=len(bound),
        unexpected_ref=unexpected,
        tail_ref_binding_same=tail == bound == expected.intersection(req.results),
        history_ref_binding_same=bridged == expected,
    )


def facts(req, source, protocol, markers, baseline):
    history = req.messages
    all_calls, results, signed, references, shape = [], [], [], [], []
    first, adjacent, pending = True, True, []
    for m in history:
        batch, matched = [], []
        seen_text = False
        glyphs = "U" if m["role"] == "user" else "A"
        for b in m["content"]:
            kind = b["type"]
            glyphs += {
                "tool_use": "c",
                "tool_result": "r",
                "thinking": "s",
                "text": "t",
            }.get(kind, "?")
            if kind == "tool_use":
                batch.append(b["id"])
                all_calls.append((b["id"], b["name"], b["input"]))
            elif kind == "tool_result":
                matched.append(b["tool_use_id"])
                results.append(b)
                first &= not seen_text
                references.extend(
                    part
                    for part in blocks(b["content"])
                    if part.get("type") == "tool_reference"
                )
            elif kind == "thinking":
                signed.append(b)
            else:
                seen_text = True
        shape.append(glyphs)
        adjacent &= Counter(pending) == Counter(matched)
        pending = batch
    adjacent &= not pending
    calls = [x[0] for x in all_calls]
    outputs = [b["tool_use_id"] for b in results]
    unique = (
        len(calls) == len(set(calls)) == len(outputs) == len(set(outputs))
        and set(calls) == set(outputs)
        and all(calls)
    )
    last = [
        b["tool_use_id"] for b in history[-1]["content"] if b["type"] == "tool_result"
    ]
    paired = (
        adjacent and unique and first and Counter(last) == Counter(req.results.keys())
    )
    raw = markers["outputs"]
    expected = sum(
        b["tool_use_id"] in raw
        and next(text_values(b["content"]), None) == raw[b["tool_use_id"]]
        for b in results
    )
    final = sum(
        k in raw and next(text_values(v["content"]), None) == raw[k]
        for k, v in req.results.items()
    )
    shape_status = (
        "unpaired_in_body"
        if not paired
        else "paired_in_body"
        if req.results
        else "history_only"
        if results
        else "no_tool_results"
    )
    report = dict(
        body_status=shape_status,
        shape=shape,
        stream_matches_input=req.stream is source["stream"],
        profile_same=req.profile == baseline.profile,
        launch_same=req.system == baseline.system,
        model_same=req.model == baseline.model,
        effort_same=req.effort == baseline.effort,
        tools_same=req.tools == baseline.tools,
        calls=len(calls),
        results=len(results),
        tail_results=len(req.results),
        history_pairs=paired,
        unique_pairs=unique,
        adjacent=adjacent,
        results_first=first,
        result_order_matches_calls=calls == outputs,
        original_calls_unchanged=(all_calls == raw_calls(protocol, source)),
        exact_output_by_id=expected,
        tail_exact_by_id=final,
        errors=sum(b["is_error"] for b in results),
        signed=sum(b.get("signature") == markers["signature"] for b in signed),
        empty_thoughts=sum(b.get("thinking") == "" for b in signed),
        declared_refs=sum(b.get("tool_name") == markers["mcp"] for b in references),
        result_reference_text=sum(
            text.startswith("[tool_reference:")
            for b in results
            for text in text_values(b["content"])
        ),
        followup_present=bool(req.results and req.prompt),
    )
    report.update(reference_facts(req, source, markers, results))
    for key in ("initial", "model", "extra", "user_text"):
        report[key + "_location"] = marker_locations(req, markers[key])
        report[key + "_in_prompt"] = any(
            markers[key] in t for t in text_values(req.prompt)
        )
    return report


def preflight(req, protocol):
    """Probe real preclaim validation only. No archive, process, model or tools.

    For a transcript with calls, use an in-memory placeholder containing the
    complete call set in that very transcript. Without calls, supply no slot.
    The final reservation function is replaced before any launch or storage.
    """
    from gateway import Gateway, history_keys
    from runtime import Failure
    from schema import import_seed

    req.path = PATHS.get(protocol, "/v1/messages")
    req.previous_id = req.response_id = None
    req.chat = protocol == "chat"
    req.affinity = None
    guest = object.__new__(Gateway)
    guest.mode = "live"
    guest.official = guest.archive = guest.pool = guest.passive_quota = None
    guest.lock, guest.closing = threading.Lock(), False
    guest.running, guest.saved = set(), {}
    guest._reserve = lambda *args: object()
    prefix, public = history_keys(req.messages[:-1])
    calls = {
        b["id"]: None
        for m in req.messages[-2:-1]
        for b in m["content"]
        if b["type"] == "tool_use"
    }
    sid = "fixture" if calls else None
    if calls:
        guest.saved[sid] = SimpleNamespace(
            id=sid,
            owner="fixture",
            profile=req.profile,
            path=req.path,
            prefix=prefix,
            visible_prefix=public,
            latest_signed_prefix=None,
            pending=calls,
            pending_programs={},
            pending_search=None,
            deadline=float("inf"),
            standby=False,
            tokens=req.tokens,
        )
    try:
        guest.claim("fixture", req, sid)
    except Failure as exc:
        result = {"claim": int(exc.code)}
    else:
        result = {"claim": "validated_before_reserve"}
    if not req.results and calls:
        seed = import_seed(req.messages, req.tools)
        result["standalone_seed_errors"] = sum(
            b.get("is_error") is True
            for row in seed
            for b in row["content"]
            if b["type"] == "tool_result"
        )
    return result


def inspect(row, source, markers, baselines, Adapter, Request):
    protocol = row["protocol"]
    key = protocol, row["channel"], row["requested_stream"]
    case = row["case"]
    body = copy.deepcopy(source)
    stage = "request"
    try:
        if protocol in PATHS:
            stage = "adapter"
            adapter = Adapter(PATHS[protocol], body)
            stage = "request"
            req = Request(
                adapter.body,
                native_cache=True,
                per_turn_system=True,
                declared_tools=adapter.declared_tools,
            )
        else:
            req = Request(body, native_cache=True)
    except (ValueError, TypeError) as error:
        reason = SAFE_ERRORS.get(str(error), "other_validation")
        if reason == "expected_text" and row.get("parsed", {}).get("references", 0):
            reason = "reference_not_text"
        return dict(stage=stage + "_rejected", reason=reason)
    if case == ("first" if protocol == "messages" else "parallel"):
        baselines[key] = req
    baseline = baselines.get(key)
    result = facts(req, source, protocol, markers, baseline or req)
    if case in INVALID or case in CACHE:
        result.update(preflight(req, protocol))
    if baseline is None:
        for field in (
            "launch_same",
            "profile_same",
            "model_same",
            "effort_same",
            "tools_same",
        ):
            result[field] = None
    return dict(stage="parsed", **result)


def compare(row, orbit):
    info = {k: row[k] for k in ("case", "protocol", "channel", "requested_stream")}
    kind = category(row["case"])
    rust = row.get("out", {})
    original = dict(
        stage=row["stage"],
        reason=row.get("reason"),
        static_system_same=row.get("static_system_same"),
        tail_results=row["trailing"],
        continuation=row.get("continuation"),
        **rust,
    )
    if kind == "malformed_pair":
        verdict = (
            "malformed_rejected"
            if orbit["stage"] != "parsed"
            else "malformed_unpaired"
            if not orbit["history_pairs"]
            else "malformed_review"
        )
    elif kind == "invalid_role":
        verdict = (
            "both_rejected"
            if not rust and orbit["stage"] != "parsed"
            else "invalid_review"
        )
    elif kind == "native_cache_policy":
        verdict = (
            "native_cache_parsed"
            if orbit["stage"] == "parsed"
            else "native_cache_rejected"
        )
    elif not rust or orbit["stage"] != "parsed":
        verdict = "parser_difference"
    elif not orbit["history_pairs"]:
        verdict = "pairing_difference"
    else:
        verdict = "both_parsed"
    delta, representation = [], []
    if rust and orbit["stage"] == "parsed":
        for name in (
            "calls",
            "results",
            "results_first",
            "unique_pairs",
            "adjacent",
            "result_order_matches_calls",
            "exact_output_by_id",
            "errors",
            "signed",
        ):
            if rust[name] != orbit[name]:
                delta.append(name)
        # Each reference must be present once in history AND once at delivery.
        if not (
            rust["declared_refs"] == orbit["declared_refs"] == orbit["bridged_refs"]
        ):
            delta.append("declared_refs")
        for name in ("history_ref_binding_same", "tail_ref_binding_same"):
            if not orbit[name]:
                delta.append(name)
        if orbit["unexpected_ref"]:
            delta.append("unexpected_ref")
        if rust["declared_refs"] != orbit["declared_refs"]:
            representation.append("reference_bridge")
        if rust["ref_placeholders"] != orbit["result_reference_text"]:
            representation.append("unlisted_reference")
        if rust["empty_thoughts"] != orbit["empty_thoughts"]:
            representation.append("empty_thoughts")
        if row["trailing"] != orbit["tail_results"]:
            delta.append("tail_results")
        if orbit["tail_exact_by_id"] != orbit["tail_results"]:
            delta.append("tail_output")
        if not orbit["original_calls_unchanged"]:
            delta.append("call_arguments")
        for name in ("initial", "model", "extra", "user_text"):
            loc = name + "_location"
            if len(rust[loc]) != len(orbit[loc]):
                delta.append(name + "_count")
            elif rust[loc] != orbit[loc]:
                representation.append(loc)
    return dict(
        **info,
        kind=kind,
        verdict=verdict,
        original=original,
        orbit=orbit,
        differences=delta,
        representation=representation,
    )


def child():
    sys.addaudithook(read_only)
    sys.path.insert(0, str(Path(sys.argv[2]).resolve()))
    from openai_compat import Adapter
    from schema import Request

    markers = json.loads(sys.stdin.buffer.readline())
    baselines = {}
    reference = hashlib.sha256()
    count = 0
    for line in sys.stdin.buffer:
        hdr, data = line.rstrip(b"\n").split(b"\t", 1)
        reference.update(hdr + b"\n")
        count += 1
        row, source = json.loads(hdr), json.loads(data)
        assert source["stream"] is row["requested_stream"]
        orbit = inspect(row, source, markers, baselines, Adapter, Request)
        serialized = json.dumps(compare(row, orbit), separators=(",", ":"))
        forbidden = [v for v in markers.values() if isinstance(v, str)]
        forbidden.extend(markers["outputs"].keys())
        forbidden.extend(markers["outputs"].values())
        assert all(not val or val not in serialized for val in forbidden)
        print(serialized)
    assert count == 272 and reference.hexdigest() == BASELINE
    assert len(baselines) == 12


def csv_record(item):
    rust = item["original"]
    orbit = item["orbit"]
    return dict(
        protocol=item["protocol"],
        scenario=item["case"],
        category=item["kind"],
        verdict=item["verdict"],
        upstream=rust["stage"],
        orbit=orbit["stage"],
        reason=orbit.get("reason") or rust["reason"],
        upstream_shape=" ".join(rust.get("shape", [])),
        orbit_shape=" ".join(orbit.get("shape", [])),
        upstream_tool_flag=rust.get("continuation"),
        orbit_body=orbit.get("body_status"),
        upstream_tail=rust["tail_results"],
        orbit_tail=orbit.get("tail_results"),
        upstream_placeholders=rust.get("placeholders"),
        upstream_demoted=rust.get("outputs_demoted_to_text"),
        orbit_calls_unchanged=orbit.get("original_calls_unchanged"),
        orbit_outputs=orbit.get("exact_output_by_id"),
        upstream_outputs=rust.get("exact_output_by_id"),
        orbit_followup=orbit.get("followup_present"),
        upstream_static_same=rust["static_system_same"],
        orbit_launch_same=orbit.get("launch_same"),
        orbit_profile_same=orbit.get("profile_same"),
        orbit_effort_same=orbit.get("effort_same"),
        orbit_model_same=orbit.get("model_same"),
        orbit_tools_same=orbit.get("tools_same"),
        upstream_refs=rust.get("declared_refs"),
        orbit_bridged=orbit.get("bridged_refs"),
        orbit_tail_bound=orbit.get("tail_bound_refs"),
        tail_ref_binding_same=orbit.get("tail_ref_binding_same"),
        upstream_model=" ".join(rust.get("model_location", [])),
        orbit_model=" ".join(orbit.get("model_location", [])),
        orbit_model_in_prompt=orbit.get("model_in_prompt"),
        live_preclaim=orbit.get("claim"),
        standalone_seed_errors=orbit.get("standalone_seed_errors"),
        differences=" ".join(item["differences"]),
        representation=" ".join(item["representation"]),
    )


def checks(items):
    failures = []
    for item in items:
        name, verdict = item["case"], item["verdict"]
        trial = item["orbit"]
        good = verdict not in {"malformed_review", "invalid_review"}
        if item["kind"] == "ordinary":
            # Keep the known Environment policy difference in the report.
            allowed = {"model_count"} if name == "mixed_env_model" else set()
            good = (
                verdict == "both_parsed"
                and not (set(item["differences"]) - allowed)
                and trial["history_pairs"]
                and trial["stream_matches_input"]
            )
            if name in {
                "old_marker_and_model",
                "old_string_and_model",
                "model_without_control",
                "signed_search_model",
                "cache_moved",
                "cache_tail",
            }:
                good &= (
                    trial.get("profile_same") is True
                    and trial.get("tail_results") == 2
                    and trial.get("model_in_prompt") is True
                )
            if name in {
                "continued_after_model",
                "signed_search_mcp_next",
                "second_pair",
            }:
                good &= trial.get("model_in_prompt") is False
            if name in {
                "result_with_text",
                "text_between_results",
                "result_then_user",
                "result_followed_by_model_and_text",
            }:
                good &= trial.get("user_text_in_prompt") is True
            if name == "mixed_env_model":
                good &= trial.get("extra_in_prompt") is True
        if not good:
            failures.append(item["protocol"] + "/" + name)
    return failures


def run():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--slot", type=Path, default=SLOT)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if not __debug__:
        parser.error("this check requires Python assertions")
    env = {"HOME": str(Path.cwd()), "TMPDIR": str(Path.cwd())}
    slot = args.slot.resolve(strict=True)
    binary = args.binary.resolve(strict=True)
    output = args.output or HERE / datetime.now(timezone.utc).strftime(
        "run-%Y%m%dT%H%M%S%fZ"
    )
    assert (slot / "schema.py").is_file()
    # The source of the original Rust rows is unchanged. Compare the builder
    # output byte-for-byte before letting the request parser inspect bodies.
    baseline = subprocess.run(
        [binary], capture_output=True, cwd=Path.cwd(), env=env, timeout=120, check=True
    )
    if hashlib.sha256(baseline.stdout).hexdigest() != BASELINE:
        raise SystemExit(
            "Upstream result mismatch. Check the source revision, lockfile and serde ordering."
        )
    proc = subprocess.run(
        [binary, "--orbit-pipe", sys.executable, Path(__file__).resolve(), slot],
        capture_output=True,
        cwd=Path.cwd(),
        env=env,
        timeout=120,
    )
    if proc.returncode:
        for line in proc.stderr.decode("utf-8", "replace").splitlines():
            if line.startswith("offline_worker_failure:") and all(
                c.isalnum() or c in ":_" for c in line
            ):
                print(line, file=sys.stderr)
        raise SystemExit("Offline matrix failed. No request or error body exported.")
    items = list(map(json.loads, proc.stdout.splitlines()))
    assert len(items) == 272
    groups = defaultdict(list)
    for item in items:
        if item["orbit"]["stage"] == "parsed":
            assert item["orbit"]["stream_matches_input"]
        groups[(item["protocol"], item["case"])].append(item)
    assert len(groups) == 68
    cases = []
    for group in groups.values():
        assert len(group) == 4
        assert {(i["channel"], i["requested_stream"]) for i in group} == {
            (c, s) for c in ("CcNativeCrag", "CcNativeShm") for s in (False, True)
        }
        assert (
            len(
                {
                    json.dumps(
                        {
                            k: v
                            for k, v in item.items()
                            if k not in {"channel", "requested_stream"}
                        },
                        sort_keys=True,
                    )
                    for item in group
                }
            )
            == 1
        )
        cases.append(group[0])

    def labels(rows):
        return [r["protocol"] + "/" + r["case"] for r in rows]

    ordinary = [r for r in cases if r["kind"] == "ordinary"]
    summary = dict(
        cases=len(cases),
        rows=len(items),
        all_four_lanes_identical=True,
        contract_failures=checks(cases),
        actual_session_checked=False,
        live_tool_execution=False,
        original_stages=dict(Counter(r["original"]["stage"] for r in cases)),
        orbit_stages=dict(Counter(r["orbit"]["stage"] for r in cases)),
        verdicts=dict(Counter(r["verdict"] for r in cases)),
        ordinary_cases=len(ordinary),
        ordinary_rejected=labels(
            r for r in ordinary if r["orbit"]["stage"] != "parsed"
        ),
        ordinary_differences={
            r["protocol"] + "/" + r["case"]: r["differences"]
            for r in ordinary
            if r["differences"]
        },
        representation_counts=dict(
            Counter(k for r in ordinary for k in r["representation"])
        ),
        original_refs=sum(r["original"].get("declared_refs", 0) for r in ordinary),
        orbit_bridged_refs=sum(r["orbit"].get("bridged_refs", 0) for r in ordinary),
        orbit_tail_bound_refs=sum(
            r["orbit"].get("tail_bound_refs", 0) for r in ordinary
        ),
        unpaired_after_parse=labels(
            r for r in cases if r["orbit"].get("history_pairs") is False
        ),
        ordinary_profile_changed={
            r["protocol"] + "/" + r["case"]: [
                k
                for k in ("launch", "model", "effort", "tools")
                if not r["orbit"][k + "_same"]
            ]
            for r in ordinary
            if r["orbit"].get("profile_same") is False
        },
    )
    malformed = [r for r in items if r["kind"] == "malformed_pair"]
    cache = [r for r in items if r["kind"] == "native_cache_policy"]
    summary["malformed_preclaim"] = dict(
        Counter(str(r["orbit"].get("claim", r["orbit"]["stage"])) for r in malformed)
    )
    summary["cache_preclaim"] = dict(
        Counter(str(r["orbit"].get("claim")) for r in cache)
    )
    summary["standalone_seed_error_counts"] = {
        r["protocol"] + "/" + r["case"]: r["orbit"]["standalone_seed_errors"]
        for r in cases
        if "standalone_seed_errors" in r["orbit"]
    }
    summary["upstream_fixture_revision"] = "43042b952c6d3c5aa1388c7cbe241d3612f43c1b"
    summary["baseline_sha256"] = hashlib.sha256(baseline.stdout).hexdigest()
    summary["slot_module_sha256"] = {
        f: hashlib.sha256((slot / f).read_bytes()).hexdigest()
        for f in (
            "schema.py",
            "turn_options.py",
            "openai_compat.py",
            "openai_input.py",
            "openai_web.py",
            "contracts.py",
            "media.py",
            "gateway.py",
            "admission.py",
        )
    }
    for r in malformed:
        if not (
            r["orbit"].get("claim") == 409
            or r["orbit"]["stage"] in ("request_rejected", "adapter_rejected")
        ):
            summary["contract_failures"].append("malformed_delivery/" + r["case"])
    if summary["standalone_seed_error_counts"] != {"messages/calls_then_question": 2}:
        summary["contract_failures"].append("missing_history_seed_errors")
    if any(r["orbit"].get("claim") != "validated_before_reserve" for r in cache):
        summary["contract_failures"].append("cache_preclaim")
    if summary["ordinary_differences"]:
        summary["contract_failures"].append("ordinary_field_difference")
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    with (output / "orbit-comparison.csv").open(
        "x", newline="", encoding="utf-8"
    ) as dest:
        writer = csv.DictWriter(dest, fieldnames=csv_record(cases[0]).keys())
        writer.writeheader()
        writer.writerows(map(csv_record, cases))
    (output / "orbit-comparison.jsonl").write_bytes(proc.stdout)
    out = json.dumps(summary, indent=2, ensure_ascii=False) + "\n"
    (output / "orbit-summary.json").write_text(out, encoding="utf-8")
    print(out, end="")
    if args.check and summary["contract_failures"]:
        raise SystemExit(1)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--from-fixtures":
        try:
            child()
        except Exception as exc:
            tb = exc.__traceback__
            stack = []
            while tb:
                stack.append(str(tb.tb_lineno))
                tb = tb.tb_next
            print(
                "offline_worker_failure:" + type(exc).__name__ + ":" + ":".join(stack),
                file=sys.stderr,
            )
            raise SystemExit(1)
    else:
        run()
